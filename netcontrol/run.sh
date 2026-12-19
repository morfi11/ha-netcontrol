#!/usr/bin/with-contenv bashio
set -e

IFACE="$(bashio::config 'interface')"
if [ -z "$IFACE" ] || [ "$IFACE" = "null" ]; then
  IFACE="$(ip route show default | awk '{print $5; exit}')"
fi
export NETCONTROL_IFACE="$IFACE"
bashio::log.info "Network interface: ${IFACE}"

if bashio::config.true 'dhcp_enabled'; then
  GW="$(bashio::config 'gateway_ip')"
  DNS="$(bashio::config 'dns_servers' | paste -sd, -)"
  bashio::log.info "Starting DHCP server: gateway ${GW}, DNS ${DNS}"
  touch /data/dnsmasq.leases
  STATIC=()
  for i in $(bashio::config 'static_leases|keys'); do
    MAC="$(bashio::config "static_leases[${i}].mac" | tr -d '[:space:]' | tr 'A-F-' 'a-f:')"
    IP="$(bashio::config "static_leases[${i}].ip" | tr -d '[:space:]')"
    NAME="$(bashio::config "static_leases[${i}].name" '')"
    # dnsmasq host names: letters, digits and hyphens only
    NAME="$(echo "${NAME}" | tr ' _' '--' | tr -cd 'A-Za-z0-9-')"
    STATIC+=("--dhcp-host=${MAC},${IP}${NAME:+,${NAME}}")
    bashio::log.info "Static lease: ${MAC} -> ${IP} ${NAME}"
  done
  dnsmasq --keep-in-foreground --port=0 --log-dhcp --log-facility=- \
    --interface="${IFACE}" --bind-dynamic --dhcp-authoritative \
    --dhcp-range="$(bashio::config 'dhcp_start'),$(bashio::config 'dhcp_end'),$(bashio::config 'netmask'),$(bashio::config 'lease_time')" \
    --dhcp-option=option:router,"${GW}" \
    --dhcp-option=option:dns-server,"${DNS}" \
    --dhcp-leasefile=/data/dnsmasq.leases "${STATIC[@]}" &
  sleep 1
  kill -0 $! 2>/dev/null || bashio::exit.nok "DHCP server failed to start, check the options above."
else
  bashio::log.warning "DHCP is disabled: only devices whose gateway is set to this Pi are controlled."
fi

if bashio::services.available "mqtt"; then
  export MQTT_HOST="$(bashio::services mqtt 'host')"
  export MQTT_PORT="$(bashio::services mqtt 'port')"
  export MQTT_USER="$(bashio::services mqtt 'username')"
  export MQTT_PASSWORD="$(bashio::services mqtt 'password')"
else
  bashio::log.error "No MQTT broker found. Install the Mosquitto broker add-on and the MQTT integration."
fi

python3 /app/server.py &
# If either the DHCP server or NetControl dies, stop the add-on so it's visible
# (and restarted automatically when the add-on's Watchdog is on).
wait -n || true
bashio::exit.nok "A NetControl process stopped unexpectedly."
