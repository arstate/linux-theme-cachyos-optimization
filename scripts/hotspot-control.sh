#!/bin/bash
# hotspot-control.sh — Laptop hotspot + WiFi client jalan bareng (AP+STA, channel sama)
# Pakai: ./hotspot-control.sh start | stop | status
# Butuh otorisasi polkit (prompt password KDE) karena hostapd/NAT = root.
SSID="Laptop-Hotspot"
PASS="12345678"
# Channel & band diambil otomatis dari channel WiFi client (AP+STA wajib 1 channel)
CH="$(iw dev wlan0 info 2>/dev/null | awk '/channel/{print $2; exit}')"
CH="${CH:-11}"
if [ "$CH" -gt 14 ] 2>/dev/null; then BAND=5; else BAND=2.4; fi
PIDFILE=/run/laptop-hotspot.pid
LOGFILE=/var/log/laptop-hotspot.log
SELF="$(cd "$(dirname "$0")" && pwd)/$(basename "$0")"

as_root() {
  export DISPLAY=${DISPLAY:-:0}
  export DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS:-unix:path=/run/user/1000/bus}
  export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/1000}
  pkexec "$@"
}

case "${1:-status}" in
  start)
    as_root bash -c "
      export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
      [ -f $PIDFILE ] && kill \$(cat $PIDFILE) 2>/dev/null
      pkill -x hostapd 2>/dev/null; sleep 1
      iw dev wlan0ap del 2>/dev/null; iw dev ap0 del 2>/dev/null
      sysctl -q -w net.ipv4.ip_forward=1
      create_ap --daemon --pidfile $PIDFILE --logfile $LOGFILE -c $CH --freq-band $BAND --ieee80211n --ieee80211ac wlan0 wlan0 '$SSID' '$PASS' </dev/null >/dev/null 2>&1
      sleep 3
      iptables -t nat -C PREROUTING -i ap0 -p udp --dport 53 -j REDIRECT --to-ports 5353 2>/dev/null || \
        iptables -t nat -I PREROUTING 1 -i ap0 -p udp --dport 53 -j REDIRECT --to-ports 5353
      iptables -t nat -C PREROUTING -i ap0 -p tcp --dport 53 -j REDIRECT --to-ports 5353 2>/dev/null || \
        iptables -t nat -I PREROUTING 1 -i ap0 -p tcp --dport 53 -j REDIRECT --to-ports 5353
      echo '--- STATUS ---'; iw dev | grep -E 'Interface|type|ssid|channel'; ip -brief addr | grep -E 'wlan0|ap0'
    "
    ;;
  stop)
    as_root bash -c "
      export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
      [ -f $PIDFILE ] && kill \$(cat $PIDFILE) 2>/dev/null
      pkill -x hostapd 2>/dev/null
      pkill -f 'dnsmasq -C /tmp/create_[a]p' 2>/dev/null
      rm -f $PIDFILE
      echo 'hotspot stopped'
    "
    ;;
  status)
    echo "--- interface ---"; iw dev | grep -E "Interface|type|ssid|channel"
    echo "--- ip ---"; ip -brief addr | grep -E "wlan0|ap0"
    echo "--- SSID/PASS ---"; echo "$SSID / $PASS (channel $CH)"
    ;;
esac
