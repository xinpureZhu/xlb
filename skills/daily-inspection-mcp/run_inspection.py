#!/usr/bin/env python3
"""Merged daily inspection for a prod namespace.

One card, one report: actionable issues (alerts, CronJob liveness, CNI, K8s
events, spikes, backlogs, middleware peaks) plus the health snapshot (alerts
diff, 5xx, P99, restarts) — replacing the two earlier reports, one of which lost
its data source when Grafana moved to Feishu SSO.
"""

import argparse
import datetime as dt
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "_shared"))

import collect as c  # noqa: E402
import gitops_deps  # noqa: E402
import prom  # noqa: E402
import report as rp  # noqa: E402
import feishu_card as fc  # noqa: E402
from prom import WARN, GrafanaAuthError, GrafanaError, Prom  # noqa: E402

OUT_DIR = os.path.expanduser("~/.xlb/reports/daily")
USER_ID = "ou_5d3dc8766fa70f73a8c0ace68cbbb565"

CLUSTERS = ("prod", "prod-136")
SLS_PROJECTS = {
    "prod": "k8s-log-cb5b365bf5d49464d981e2b4cfc44dc55",
    "prod-136": "k8s-log-c05835d000bf84c359dc29ffd29230f89",
}
TRAFFIC = ('sum(increase(istio_requests_total{destination_workload!="waypoint",'
           'destination_service_namespace="%s"}[1h]))')
PODS = 'count(kube_pod_info{namespace="%s"})'
ALERTS = 'count(ALERTS{alertstate="firing",namespace="%s"})'


def choose_cluster(ns, forced=None, clients=None):
    """(cluster, notes): report the cluster actually serving the namespace.

    traffic moved between prod and prod-136 during the cutover, so a fixed
    datasource silently reports the drained cluster as healthy. The busiest
    cluster wins; the split is always stated, and the drained side's remaining
    load is named rather than dropped.
    """
    if forced:
        return forced, []
    if clients is None:
        clients = {e: prom.mcp_prom(e) for e in CLUSTERS}
        clients = {e: p for e, p in clients.items() if p}
    if not clients:
        return None, []
    probe = {}
    for env, p in clients.items():
        probe[env] = {
            "traffic": max(p.num(TRAFFIC % ns), 0.0),
            "pods": max(p.num(PODS % ns), 0.0),
            "alerts": max(p.num(ALERTS % ns), 0.0),
        }
    ranked = sorted(probe, key=lambda e: (-probe[e]["traffic"], -probe[e]["pods"]))
    primary = ranked[0]
    if not any(v["traffic"] or v["pods"] for v in probe.values()):
        return primary, []
    notes = ["数据源 %s 集群（近 1h %s 请求 %.0f）"
             % (primary, ns, probe[primary]["traffic"])]
    sent = probe[primary]["traffic"] or 1.0
    for env in ranked[1:]:
        v = probe[env]
        if not (v["pods"] or v["alerts"] or v["traffic"]):
            continue
        notes.append("另一集群 %s 仍有 %.0f Pod / %.0f 条 firing 告警 / 近 1h 请求 %.0f"
                     "（占 %.0f%%），未纳入本卡明细"
                     % (env, v["pods"], v["alerts"], v["traffic"],
                        100.0 * v["traffic"] / (sent + v["traffic"])))
    return primary, notes


def build_report(ns, skip_cloud=False, client=None, notes=(), cluster=None):
    p = client or Prom()
    if notes and client is not None:
        WARN.extend(notes)
    if cluster in SLS_PROJECTS:
        c.SLS_PROJECT = SLS_PROJECTS[cluster]
    if not p.num("count(up)"):
        raise GrafanaError("Prometheus returned no series")
    k = c.k8s_summary(p, ns)
    mongo = redis = mq = kafka = events = backlog = []
    cloud_ok = False
    if skip_cloud:
        c.CLOUD_SKIPPED.append("--skip-cloud")
        c.WARN.append("云侧检查已跳过（--skip-cloud）：MongoDB/Redis/MQ/K8s 事件未检查")
    else:
        cloud_ok = c.preflight_cloud()
        if cloud_ok:
            sys.stderr.write("[cloud] MongoDB / Redis / RocketMQ / Kafka / SLS events\n")
            mongo = c.mongo_health(ns)
            redis = c.redis_health(ns)
            deps = gitops_deps.collect(ns)
            mq = c.mq_lag(ns, deps["groups"])
            kafka = c.kafka_lag(p, ns, deps)
            backlog = sorted((c.kafka_backlog_peak(deps["kafka"]) or {}).values(),
                             key=lambda x: -x["peak"])
            events = c.k8s_events(ns)
    d = rp.build(ns, k, mongo, redis, mq, kafka, events, backlog)
    # Categories whose check never ran are "unknown", not "resolved": carrying
    # them over stops a broken credential from reading as an overnight recovery.
    unverified = set()
    if not cloud_ok:
        unverified |= {"积压", "MongoDB", "Redis", "事件"}
    if not d["events_ok"]:
        unverified.add("事件")
    return d, tuple(unverified)


def send_card(d, date, ns, key=None):
    key = key or "xlb-daily-%s-%s" % (ns, date)
    try:
        info = fc.send(rp.render_card(d), USER_ID, key)
    except RuntimeError as e:
        # A schema the server rejects must not cost the day's report: fall back
        # to the 1.0 layout with a distinct key so the retry is not deduped.
        if rp.CARD_SCHEMA == "1.0":
            raise
        print("[warn] 2.0 card rejected（%s），回退 1.0 卡片" % str(e)[:120])
        info = fc.send(rp.render_card(d, "1.0"), USER_ID, key + "-v1")
    print("[sent] message_id=%s" % info.get("message_id"))


def send_failure(ns, err, date):
    """A cron that dies silently looks exactly like a healthy morning."""
    payload = fc.card("%s 巡检未执行" % ns, "red", [
        fc.md("**巡检脚本未能生成报告**\n%s" % str(err)[:300]),
        fc.note("幂等键 %s-fail；修复后手动重跑 run.sh 即可补发当日卡片"
                % ("xlb-daily-%s-%s" % (ns, date))),
    ])
    try:
        info = fc.send(payload, USER_ID, "xlb-daily-%s-%s-fail" % (ns, date))
        print("[sent] failure notice message_id=%s" % info.get("message_id"))
    except RuntimeError as e:
        print("[fail] notify: %s" % e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--namespace", default="goods")
    ap.add_argument("--no-send", action="store_true")
    ap.add_argument("--skip-cloud", action="store_true")
    ap.add_argument("--print-card", action="store_true")
    ap.add_argument("--date", default=dt.datetime.now().strftime("%Y%m%d"))
    ap.add_argument("--cluster", choices=CLUSTERS,
                    help="指定数据源集群；默认按 goods 近 1h 流量自动选择")
    ap.add_argument("--idempotency-key",
                    help="覆盖默认幂等键；当天已用默认键发过卡片时补发用")
    a = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    cluster, notes = choose_cluster(a.namespace, a.cluster)
    client = prom.mcp_prom(cluster) if cluster else None
    print("[source] %s" % (cluster or "grafana"))
    try:
        d, unverified = build_report(a.namespace, a.skip_cloud, client=client,
                                     notes=notes, cluster=cluster)
    except GrafanaAuthError as e:
        print("[preflight] %s" % e)
        if not a.no_send:
            send_failure(a.namespace, e, a.date)
        return 2
    except GrafanaError as e:
        print("[preflight] %s" % e)
        if not a.no_send:
            send_failure(a.namespace, e, a.date)
        return 1

    # Only the authoritative daily run persists streaks; a preview works off a
    # different data window and would corrupt the recorded history.
    d = rp.mark_recurrence(d, persist=not a.no_send, unverified=unverified)
    text = rp.render_text(d)
    # A preview must not overwrite the report the daily run actually sent.
    path = os.path.join(OUT_DIR, "%s-%s%s.md"
                        % (a.namespace, a.date, ".preview" if a.no_send else ""))
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    print(text)
    print("\n[saved] %s" % path)
    if a.print_card:
        print(json.dumps(rp.render_card(d), ensure_ascii=False, indent=2))
    if a.no_send:
        print("[skip] send disabled")
        return 0
    send_card(d, a.date, a.namespace, a.idempotency_key)
    return 0


if __name__ == "__main__":
    sys.exit(main())