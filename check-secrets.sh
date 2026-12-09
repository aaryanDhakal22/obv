#!/bin/sh
# check-secrets.sh: refuse to start the stack with a setting that leaves a public door open. `task up` runs it under the
# same `doppler run` as the stack, before `docker compose up`. Names only: no value is ever printed.
#
#   GRAFANA_ADMIN_PASSWORD   Grafana is public (metrics.quiccpos.com). Unset, compose's default makes a NEW Grafana's
#                            login admin / admin (Grafana sets it once, when its database is created: a `task reset`, a
#                            new box). Refused: unset, empty, or a well-known default.
#   GF_AUTH_ANONYMOUS_ENABLED  true = anyone on the internet reads every dashboard, trace and log. Refused when true.
#   OTLP_BEARER_TOKEN        the public OTLP receiver's token (otlp.quiccpos.com). Unset, the collector refuses to start
#                            ("no bearer token provided"; tests/test_secrets_guard.py); said here first, by name.
# Exit 0 = start; 1 = refused (each reason on its own line).
fail=0
refuse() { echo "check-secrets: REFUSED: $*" >&2; fail=1; }

pw_lc=$(printf '%s' "${GRAFANA_ADMIN_PASSWORD:-}" | tr '[:upper:]' '[:lower:]')
case "$pw_lc" in
  "") refuse "GRAFANA_ADMIN_PASSWORD is not set (Doppler obv): a new Grafana would open as admin / admin on the internet" ;;
  admin|password|changeme|grafana) refuse "GRAFANA_ADMIN_PASSWORD is a well-known default: set a real one in Doppler obv" ;;
esac
case "$(printf '%s' "${GF_AUTH_ANONYMOUS_ENABLED:-false}" | tr '[:upper:]' '[:lower:]')" in
  true|1|yes|on) refuse "GF_AUTH_ANONYMOUS_ENABLED is on: the public Grafana would show everything without a login" ;;
esac
[ -n "${OTLP_BEARER_TOKEN:-}" ] || refuse "OTLP_BEARER_TOKEN is not set (Doppler obv): the collector will not start without it"

[ "$fail" -eq 0 ] && echo "check-secrets: ok (Grafana login set, anonymous off, OTLP token set)"
exit "$fail"
