#!/usr/bin/env bash
# Oracle Cloud の Cloud Shell で実行し、Always Free の VM を作って監視を自動開始する。
#   bash <(curl -fsSL https://raw.githubusercontent.com/matsumitsu/clinic-watch/main/deploy/oci-create.sh)
set -euo pipefail

REPO=${REPO:-https://github.com/matsumitsu/clinic-watch.git}
REF=${REF:-main}
NAME=clinic-watch

die() { echo "エラー: $*" >&2; exit 1; }
command -v oci >/dev/null || die "Oracle Cloud の Cloud Shell で実行してください"
T=${OCI_TENANCY:-}
[ -n "$T" ] || die "OCI_TENANCY が取得できません。Cloud Shell で実行してください"

REGION=$(oci iam region-subscription list --tenancy-id "$T" \
  --query 'data[?"is-home-region"]|[0]."region-name"' --raw-output)
case "$REGION" in
  ap-tokyo-1 | ap-osaka-1) ;;
  *) die "ホームリージョンが $REGION です。日本(東京/大阪)以外では予約サイトにアクセスできません" ;;
esac
o() { oci --region "$REGION" "$@"; }
echo "リージョン: $REGION"

existing=$(o compute instance list -c "$T" --display-name "$NAME" \
  --query 'data[?"lifecycle-state"!=`TERMINATED`]|[0].id' --raw-output 2>/dev/null || true)
[ -z "$existing" ] || [ "$existing" = "null" ] || die "VM「$NAME」は既に存在します ($existing)"

read -rp "予約サイトのURL (CLINIC_URL): " CLINIC_URL
read -rp "ntfy のトピック名 (NTFY_TOPIC): " NTFY_TOPIC
[ -n "$CLINIC_URL" ] || die "CLINIC_URL が空です"
[ -n "$NTFY_TOPIC" ] || die "NTFY_TOPIC が空です(通知が届かなくなります)"

# ネットワーク(既存があれば再利用)
VCN=$(o network vcn list -c "$T" --display-name "$NAME-vcn" \
  --query 'data[?"lifecycle-state"==`AVAILABLE`]|[0].id' --raw-output)
if [ -z "$VCN" ] || [ "$VCN" = "null" ]; then
  echo "ネットワークを作成中..."
  VCN=$(o network vcn create -c "$T" --display-name "$NAME-vcn" --cidr-blocks '["10.0.0.0/16"]' \
    --wait-for-state AVAILABLE --query data.id --raw-output)
  IGW=$(o network internet-gateway create -c "$T" --vcn-id "$VCN" --display-name "$NAME-igw" \
    --is-enabled true --wait-for-state AVAILABLE --query data.id --raw-output)
  RT=$(o network vcn get --vcn-id "$VCN" --query 'data."default-route-table-id"' --raw-output)
  o network route-table update --rt-id "$RT" --force \
    --route-rules "[{\"destination\":\"0.0.0.0/0\",\"destinationType\":\"CIDR_BLOCK\",\"networkEntityId\":\"$IGW\"}]" >/dev/null
fi
SUBNET=$(o network subnet list -c "$T" --vcn-id "$VCN" \
  --query 'data[?"lifecycle-state"==`AVAILABLE`]|[0].id' --raw-output)
if [ -z "$SUBNET" ] || [ "$SUBNET" = "null" ]; then
  SUBNET=$(o network subnet create -c "$T" --vcn-id "$VCN" --display-name "$NAME-subnet" \
    --cidr-block 10.0.0.0/24 --wait-for-state AVAILABLE --query data.id --raw-output)
fi

mkdir -p ~/.ssh && chmod 700 ~/.ssh
[ -f ~/.ssh/id_rsa.pub ] || ssh-keygen -q -t rsa -b 4096 -N "" -f ~/.ssh/id_rsa

ENV_B64=$(printf 'CLINIC_URL="%s"\nNTFY_TOPIC="%s"\nINTERVAL=60\n' "$CLINIC_URL" "$NTFY_TOPIC" | base64 -w0)
UD=$(mktemp)
cat > "$UD" <<EOF
#!/bin/bash
exec > /var/log/clinic-watch-setup.log 2>&1
set -eux
cd /home/ubuntu
sudo -u ubuntu git clone -b "$REF" "$REPO" clinic-watch
cd clinic-watch
SUDO_USER=ubuntu bash deploy/setup.sh
echo "$ENV_B64" | base64 -d > .env
chown ubuntu .env
chmod 600 .env
systemctl restart clinic-watch
sudo -u ubuntu bash -c 'set -a; . ./.env; set +a; .venv/bin/python watch.py --test' || true
echo SETUP_DONE
EOF

launch() { # shape, shape-config
  local img
  img=$(o compute image list -c "$T" --operating-system "Canonical Ubuntu" --operating-system-version "24.04" \
    --shape "$1" --sort-by TIMECREATED --sort-order DESC --query 'data[0].id' --raw-output)
  if [ -z "$img" ] || [ "$img" = "null" ]; then
    echo "$1 用の Ubuntu 24.04 イメージが見つかりません" >&2
    return 1
  fi
  local args=(compute instance launch -c "$T" --availability-domain "$AD" --shape "$1"
    --image-id "$img" --subnet-id "$SUBNET" --assign-public-ip true --display-name "$NAME"
    --ssh-authorized-keys-file ~/.ssh/id_rsa.pub --user-data-file "$UD"
    --wait-for-state RUNNING --query data.id --raw-output)
  [ -z "$2" ] || args+=(--shape-config "$2")
  o "${args[@]}"
}

ERR=$(mktemp)
reason() { # OCI のエラーから要点だけ表示
  local m
  m=$(grep -E '"(code|message)"' "$ERR" | sed 's/^ *//' | tr '\n' ' ' || true)
  [ -n "$m" ] || m=$(grep -v 'Waiting until\|Action completed' "$ERR" | tail -3 | tr '\n' ' ' || true)
  echo "  理由: $m"
}
ID=""
for AD in $(o iam availability-domain list -c "$T" --query 'data[].name' --raw-output | tr -d '[]",'); do
  echo "VM を作成中 (Ampere A1, $AD)..."
  ID=$(launch VM.Standard.A1.Flex '{"ocpus":1,"memoryInGBs":6}' 2>"$ERR") && break
  echo "  A1 を作成できませんでした。"; reason
  echo "VM を作成中 (AMD Micro, $AD)..."
  ID=$(launch VM.Standard.E2.1.Micro "" 2>"$ERR") && break
  echo "  Micro を作成できませんでした。"; reason
  ID=""
done
rm -f "$UD" "$ERR"
[ -n "$ID" ] || die "VM を作成できませんでした。上の「理由」を確認してください"

IP=$(o compute instance list-vnics --instance-id "$ID" --query 'data[0]."public-ip"' --raw-output)
cat <<EOF

VM を作成しました: $IP
5〜10分ほどでセットアップが終わり、スマホに「テスト通知です」が届きます。
その後、現在の空き枠が「初診に空き」として一度通知されれば正常に動作しています。

状況確認(この Cloud Shell で):
  ssh ubuntu@$IP tail -n 20 /var/log/clinic-watch-setup.log
  ssh ubuntu@$IP journalctl -u clinic-watch -n 20
EOF
