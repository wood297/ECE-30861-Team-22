#!/usr/bin/env bash
# Server setup (GETTING_STARTED.md §7.3), run on the EC2 instance by remote_deploy.sh on every deploy.
# Safe to re-run. Installs python venv tooling and Caddy, the cra systemd service, and the
# Caddyfile for $HOST (an sslip.io name, so Caddy can get a Let's Encrypt certificate). Then sends
# the service's log lines to CloudWatch (deploy/aws_logging_setup.sh has the AWS side).
#
#   sudo HOST=team22.13-58-35-224.sslip.io bash server_setup.sh
set -euo pipefail

: "${HOST:?set HOST to the public host name, e.g. team22.13-58-35-224.sslip.io}"
# remote_deploy.sh points this symlink at the live release
APP_DIR=/home/ubuntu/cra/current

export DEBIAN_FRONTEND=noninteractive
if ! command -v caddy >/dev/null; then
  apt-get update -q
  apt-get install -yq python3-venv debian-keyring debian-archive-keyring apt-transport-https curl gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -q
  apt-get install -yq caddy
fi

# Keep --workers 1: sessions and bundles live in memory, so a second process would not see them
cat > /etc/systemd/system/cra.service <<EOF
[Unit]
Description=Team 22 CRA system + tester
After=network.target

[Service]
User=ubuntu
WorkingDirectory=$APP_DIR
EnvironmentFile=-$APP_DIR/deploy/cra.env
ExecStart=$APP_DIR/.venv/bin/gunicorn --workers 1 --threads 8 --timeout 180 --bind 127.0.0.1:8000 wsgi:application
Restart=always
# The name rsyslog matches on to copy these lines to /var/log/cra/cra.log (below)
SyslogIdentifier=cra

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/caddy/Caddyfile <<EOF
$HOST {
    reverse_proxy 127.0.0.1:8000
}
EOF

systemctl daemon-reload
systemctl enable cra caddy
systemctl reload-or-restart caddy

# --- Logs to CloudWatch -------------------------------------------------------------------------
# journald stays the record on the server (journalctl -u cra). rsyslog copies the cra lines to a
# file, and the CloudWatch agent sends that file to the log group team22-cra. A failure here prints
# a warning and never fails the deploy: logs are worth less than the release going out.
CW_VERSION=1.300075.0b2061
CW_SHA256=7b22430a255ebdeae68398f83b1e36d10194c5dc8824526c0d4f26ce3b6ea696
CW_URL="https://amazoncloudwatch-agent-us-east-2.s3.us-east-2.amazonaws.com/ubuntu/amd64/$CW_VERSION/amazon-cloudwatch-agent.deb"
CW_CTL=/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl

# Writes stdin to $1 if it differs. Exit 0 if it changed, 1 if it was already the same.
write_if_changed() {
  local new
  new="$(mktemp)"
  cat > "$new"
  if [[ -f "$1" ]] && cmp -s "$new" "$1"; then
    rm -f "$new"
    return 1
  fi
  install -m 0644 "$new" "$1"
  rm -f "$new"
}

# Called in an `if`, where `set -e` doesn't apply, so each step returns on failure itself
setup_cloudwatch() {
  command -v rsyslogd >/dev/null || apt-get install -yq rsyslog >/dev/null || return 1
  install -d -o syslog -g adm -m 0750 /var/log/cra || return 1

  # One leading space is dropped (syslog adds it), so lines start as the service printed them.
  # `stop` keeps them out of /var/log/syslog, which would only duplicate the journal.
  if write_if_changed /etc/rsyslog.d/30-cra.conf <<'EOF'
template(name="CraLine" type="string" string="%$.line%\n")
if $programname == 'cra' then {
  set $.line = re_extract($msg, '^ ?(.*)$', 0, 1, $msg);
  action(type="omfile" file="/var/log/cra/cra.log" template="CraLine"
         fileOwner="syslog" fileGroup="adm" fileCreateMode="0640")
  stop
}
EOF
  then
    rsyslogd -N1 >/dev/null 2>&1 || { rm -f /etc/rsyslog.d/30-cra.conf; echo "rsyslog rejected 30-cra.conf" >&2; return 1; }
    systemctl restart rsyslog || return 1
  fi

  write_if_changed /etc/logrotate.d/cra <<'EOF' || true
/var/log/cra/cra.log {
    daily
    rotate 7
    maxsize 50M
    compress
    delaycompress
    missingok
    notifempty
    create 0640 syslog adm
    postrotate
        /usr/lib/rsyslog/rsyslog-rotate
    endscript
}
EOF

  if [[ "$(dpkg-query -W -f='${Version}' amazon-cloudwatch-agent 2>/dev/null)" != "$CW_VERSION-1" ]]; then
    local work
    work="$(mktemp -d)"
    curl -fsS --retry 3 -o "$work/agent.deb" "$CW_URL" \
      && echo "$CW_SHA256  $work/agent.deb" | sha256sum -c --quiet \
      && dpkg -i "$work/agent.deb" >/dev/null
    local status=$?
    rm -rf "$work"
    [[ $status -eq 0 ]] || return 1
  fi
  # The agent runs as cwagent; adm lets it read /var/log/cra
  usermod -aG adm cwagent || return 1
  "$CW_CTL" -a fetch-config -m ec2 -s -c "file:$APP_DIR/deploy/cloudwatch-agent.json" >/dev/null || return 1
}

if setup_cloudwatch; then
  echo "CloudWatch agent $CW_VERSION sending /var/log/cra/cra.log to team22-cra"
else
  echo "WARNING: CloudWatch log setup failed; the release deploys anyway and logs stay in journald" >&2
fi
