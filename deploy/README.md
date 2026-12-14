# Oracle Cloud 無料枠で監視する手順

予約サイトは海外IPからのアクセスを拒否するため、日本リージョンのサーバーで `watch.py` を常時動かします。

## かんたんな方法(推奨)

アカウント作成後、Oracle Cloud の管理画面右上の「>_」アイコンから **Cloud Shell** を開き、次を貼り付けて実行します。

```sh
bash <(curl -fsSL https://raw.githubusercontent.com/matsumitsu/clinic-watch/main/deploy/oci-create.sh)
```

予約サイトのURLと ntfy のトピック名を聞かれるので入力すると、ネットワーク・VM の作成から監視開始までを自動で行います。
5〜10分後にスマホへ「テスト通知です」が届けば完了です。
以下は手動で行う場合の手順です。

## 1. アカウント作成

1. https://signup.cloud.oracle.com/ で登録する(本人確認でクレジットカードが必要。無料枠内なら請求なし)。
2. **ホームリージョンは「Japan East (Tokyo)」か「Japan Central (Osaka)」を選ぶ**。後から変更できません。

## 2. VM 作成

1. メニュー「コンピュート」→「インスタンス」→「インスタンスの作成」。
2. イメージ: **Canonical Ubuntu 24.04**。
3. シェイプ: **VM.Standard.E2.1.Micro**(Always Free 対象)。
   Ampere A1(Always Free 対象)が作成できればそちらの方が快適です。
4. 「SSHキーの追加」で **秘密キーを保存** する。
5. 作成後、表示される **パブリックIPアドレス** を控える。

## 3. セットアップ

PC のターミナル(Windows なら PowerShell)から:

```sh
ssh -i ダウンロードした秘密キー ubuntu@パブリックIP
```

サーバー上で:

```sh
git clone https://github.com/matsumitsu/clinic-watch.git
cd clinic-watch
sudo bash deploy/setup.sh
nano .env          # CLINIC_URL と NTFY_TOPIC を記入して保存
```

値は `CLINIC_URL="https://..."` のようにダブルクォートで囲んでください。

## 4. 動作確認と起動

```sh
set -a; . ./.env; set +a
.venv/bin/python watch.py --test   # スマホに ntfy のテスト通知が届くこと
.venv/bin/python watch.py --once   # 「空き N 件」と表示され、エラーが出ないこと
sudo systemctl restart clinic-watch
journalctl -u clinic-watch -f       # ログ確認(Ctrl+C で抜ける)
```

サーバーが再起動しても自動で監視を再開します。監視エラーが5回続くと ntfy に「clinic-watch error」が届きます。

## 更新するとき

```sh
cd ~/clinic-watch && git pull && sudo systemctl restart clinic-watch
```

## 注意

- Oracle は長期間ほぼ使われていない Always Free インスタンスを回収することがあります。
  止まっていたら VM を起動し直してください(アカウントを従量課金にアップグレードすると回収対象外になり、無料枠内なら請求はありません)。
