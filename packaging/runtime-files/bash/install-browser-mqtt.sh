#!/bin/bash
# Shared by Raspberry Pi images, the Linux installer and offline release upgrades.
set -euo pipefail

broker=/etc/mosquitto
web=/etc/lighttpd
config=$broker/mosquitto.conf
if [[ -f $broker/conf.d/pioreactor.conf ]]; then
    config=$broker/conf.d/pioreactor.conf
fi

# Scope the existing password file to TCP. The public browser account must
# never authenticate on TCP or inherit the permissions of a worker.
if ! grep -qxF "acl_file $broker/ui.acl" "$config"; then
    grep -qxF 'listener 1883' "$config"
    grep -qxF 'listener 9001' "$config"
    grep -qxF "password_file $broker/pw.txt" "$config"
    if grep -Eq '^(per_listener_settings|acl_file|plugin|auth_plugin) ' "$config"; then
        echo "Custom Mosquitto access policy in $config requires manual migration." >&2
        exit 1
    fi
fi

printf 'user pioreactor_ui\ntopic read pioreactor/#\n' > "$broker/ui.acl"
# Mosquitto 2.1 refuses -c for an existing file. Preserve the salted hash on repeat updates.
if [[ ! -e $broker/ui.pw ]]; then
    mosquitto_passwd -b -c "$broker/ui.pw" pioreactor_ui read-only
fi
chown root:mosquitto "$broker/ui.acl" "$broker/ui.pw"
chmod 0640 "$broker/ui.acl" "$broker/ui.pw"

if ! grep -qxF "acl_file $broker/ui.acl" "$config"; then
    pending=$(mktemp "$config.XXXXXX")
    trap 'rm -f "$pending"' EXIT
    awk -v broker="$broker" '
        BEGIN { print "per_listener_settings true" }
        $0 == "password_file " broker "/pw.txt" || $0 == "allow_anonymous false" { next }
        /^listener 9001$/ {
            print "allow_anonymous false"
            print "password_file " broker "/pw.txt"
            print "listener 9001 127.0.0.1"
            print "allow_anonymous false"
            print "password_file " broker "/ui.pw"
            print "acl_file " broker "/ui.acl"
            next
        }
        { print }
    ' "$config" > "$pending"
    chmod --reference="$config" "$pending"
    chown --reference="$config" "$pending"
    mv "$pending" "$config"
fi

cat > "$web/mqtt-origin.lua" <<'LUA'
local r = lighty.r
local origin = r.req_header["Origin"]
local scheme = r.req_attr["uri.scheme"]
local authority = r.req_attr["uri.authority"]
if not origin or not authority or origin ~= scheme .. "://" .. authority then
    return 403
end
return 0
LUA
cat > "$web/conf-available/53-mqtt-origin.conf" <<'CONF'
server.modules += ( "mod_magnet" )
$HTTP["url"] == "/mqtt" {
  magnet.attract-raw-url-to = ( "/etc/lighttpd/mqtt-origin.lua" )
}
CONF
ln -sfn ../conf-available/53-mqtt-origin.conf "$web/conf-enabled/53-mqtt-origin.conf"
lighttpd -tt -f "$web/lighttpd.conf"
