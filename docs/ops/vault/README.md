# Vault cho connector Google của Aevra (ADR-213 §15, P8 8.3a)

Thư mục này chứa **bản nháp** để chủ dự án tự áp dụng. Không có gì ở đây được chạy tự động. Từ 8.3b app dùng `src/infrastructure/vault_kv.py` và `src/infrastructure/connector_credentials.py` chỉ khi `ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1` (mục "Bật connector Google trong app" bên dưới).

- `aevra-connector-google.hcl`: policy hẹp. App chỉ có `create`/`update`/`read` trên `secret/data/aevra/connector/google/*`, `read`/`delete` trên `secret/metadata/aevra/connector/google/*`, cộng `auth/token/lookup-self`, `renew-self`, `revoke-self`. Không `list`, không mount khác, không `sys/*`.
- Bản ghi mỗi chủ sở hữu: `secret/aevra/connector/google/<owner_uuid>` trên mount KV v2 `secret` có sẵn.

## Nguyên tắc

- **Root token không bao giờ vào mã ứng dụng.** Các lệnh dưới đây là lệnh quản trị, chủ dự án chạy trong shell của mình với token quản trị của mình; app chỉ dùng AppRole.
- App không đọc `VAULT_TOKEN`, không đọc `vault-init.json`, không import `infras/scripts/vault_static_secret.py` (script đó rơi về root token).
- Token AppRole chỉ nằm trong RAM, sống 5 phút (tối đa 15 phút), và bị `revoke-self` ngay sau mỗi thao tác.

## Lệnh chủ dự án chạy (một lần)

```bash
cd ~/Workspace/Server
export VAULT_ADDR=https://127.0.0.1:8200
export VAULT_CACERT="$PWD/infras/vault-server/tls/ca.crt"
# Đăng nhập bằng phương thức quản trị của chủ dự án (chỉ trong shell này).

# 1. Bật AppRole nếu chưa có
vault auth list -format=json | python3 -c 'import json,sys; sys.exit(0 if "approle/" in json.load(sys.stdin) else 1)' \
  || vault auth enable approle

# 2. Ghi policy (sau khi đã đọc và duyệt file .hcl)
vault policy write aevra-connector-google ai/docs/ops/vault/aevra-connector-google.hcl

# 3. Tạo role: token service, không kèm policy default, TTL 5 phút, tối đa 15 phút
vault write auth/approle/role/aevra-connector \
  token_policies=aevra-connector-google \
  token_no_default_policy=true \
  token_type=service \
  token_ttl=5m \
  token_max_ttl=15m

# 4. Ghi role_id + secret_id vào file 0600 trong $AEVRA_SECRETS_DIR (giá trị không đi qua argv hay màn hình)
# Chạy trong subshell với set -eu: thiếu biến, thư mục sai hay file đã tồn tại thì dừng trước khi tạo secret_id.
(
  set -eu
  : "${AEVRA_SECRETS_DIR:?đặt AEVRA_SECRETS_DIR trước bước 4}"
  test -d "$AEVRA_SECRETS_DIR"
  OUT="$AEVRA_SECRETS_DIR/vault-approle-aevra-connector.json"
  test ! -e "$OUT"
  umask 077
  TMP=$(mktemp -d)
  trap 'rm -rf "$TMP"' EXIT
  vault read -format=json auth/approle/role/aevra-connector/role-id > "$TMP/role.json"
  vault write -f -format=json auth/approle/role/aevra-connector/secret-id > "$TMP/secret.json"
  python3 - "$TMP/role.json" "$TMP/secret.json" "$OUT" <<'PY'
import json, os, sys
role = json.load(open(sys.argv[1]))["data"]["role_id"]
secret = json.load(open(sys.argv[2]))["data"]["secret_id"]
fd = os.open(sys.argv[3], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as handle:
    json.dump({"role_id": role, "secret_id": secret}, handle)
PY
  stat -c '%a %U %h' "$OUT"   # phải in: 600 <user chạy app> 1
)
```

App từ chối file AppRole nếu: không phải file thường, là symlink, có hơn một hard link, không thuộc uid đang chạy app, mode khác đúng `0600` (cả `0400` và `0640` đều bị từ chối), lớn hơn 2 KiB, hoặc JSON không có đúng hai khóa chuỗi `role_id` và `secret_id` (mã lỗi `vault_config_invalid`).

## Bật connector Google trong app (8.3b, ADR-213 §16) — chủ dự án làm

Mặc định tắt; khi tắt app không đọc file nào dưới đây và không gọi Vault hay Google. Các bước, sau khi đã làm 4 bước ở trên:

1. **OAuth client** (Google Cloud Console, loại *Web application*): đăng ký redirect URI `http://127.0.0.1:7090/api/v1/harness/connectors/google/callback`, `http://localhost:7090/api/v1/harness/connectors/google/callback` (và `https://<máy>.ts.net/api/v1/harness/connectors/google/callback` khi ADR-220 đã nối). Tải JSON về, đặt trong `$AEVRA_SECRETS_DIR` với `chmod 0600` (file thường, thuộc user chạy app, một hard link, ≤ 8 KiB; `auth_uri`/`token_uri` phải đúng URL Google mặc định). Không mở hay dán nội dung file vào chat, log hay git.
2. **Khóa trong `<AEVRA_SECRETS_DIR>/common.env`** (giá trị viết trơn, một dòng mỗi khóa; xem `stacks/common.env.example`):

   ```bash
   ASSISTANT_CONNECTOR_GOOGLE_ENABLED=1
   ASSISTANT_GOOGLE_OAUTH_CLIENT_FILE=<đường dẫn tuyệt đối tới file client 0600>
   ASSISTANT_CONNECTOR_VAULT_APPROLE_FILE=<đường dẫn tuyệt đối tới vault-approle-aevra-connector.json>
   # Tùy chọn; mặc định https://127.0.0.1:8200 và ../infras/vault-server/tls/ca.crt cạnh repo ai
   # ASSISTANT_CONNECTOR_VAULT_ADDR=https://127.0.0.1:8200
   # ASSISTANT_CONNECTOR_VAULT_CA_FILE=<đường dẫn tuyệt đối tới CA của Vault>
   ```

   Cờ chỉ nhận `0`, `1` hoặc bỏ dòng; giá trị khác (kể cả rỗng) làm app dừng khi khởi động.
3. **Kiểm rồi khởi động lại stack:**

   ```bash
   stacks/bin/aevra-stack preflight core     # từ chối theo tên khóa nếu file thiếu/sai quyền/sai hình dạng
   stacks/bin/aevra-stack down core
   stacks/bin/aevra-stack up core
   ```

   Nếu cấu hình bị app từ chối, app vẫn chạy, log có `product_connector_disabled code=…` và panel **Kết nối** hiện "Chưa sẵn sàng".
4. **Kết nối:** mở Aevra trên `http://127.0.0.1:7090` (hoặc `localhost`), panel **Kết nối** → **Kết nối Google** → đồng ý trên trang Google → trình duyệt quay về panel với trạng thái "Đã kết nối" và danh sách quyền. App chỉ lưu refresh token (cùng `client_id`/`client_secret`) vào `secret/aevra/connector/google/<owner_uuid>`.
5. **Tắt / rollback:** bấm **Ngắt kết nối** trước (revoke ở Google rồi xóa bản ghi Vault), sau đó đặt cờ `0` hoặc bỏ dòng và `down`/`up` lại.

## Xoay vòng / thu hồi

```bash
# Liệt kê accessor của secret_id hiện có
vault list auth/approle/role/aevra-connector/secret-id
# Hủy một secret_id cũ theo accessor
vault write auth/approle/role/aevra-connector/secret-id-accessor/destroy secret_id_accessor=<accessor>
```

Sau khi hủy, chạy lại bước 4 với tên file mới (bước 4 dùng `O_EXCL`, không ghi đè file cũ), đổi cấu hình app sang file mới rồi xóa file cũ.

## Ghi chú

- Có thể thêm `token_bound_cidrs`/`secret_id_bound_cidrs`, nhưng Vault chạy trong Docker với cổng ánh xạ nên địa chỉ nguồn Vault thấy có thể là gateway của bridge chứ không phải `127.0.0.1`; kiểm trước khi bật để không khóa app.
- Mã lỗi hữu hạn phía app: `vault_unavailable`, `vault_config_invalid`, `vault_root_token_refused`, `connector_not_connected`, `connector_record_invalid`, `vault_cas_conflict`.
