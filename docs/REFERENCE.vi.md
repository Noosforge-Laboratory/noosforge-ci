# Tài liệu tham khảo noosforge-ci

[English](REFERENCE.md) · **Tiếng Việt** · [Về README](../README.vi.md)

> Tách ra từ `tools/local-ci` của noospire ở commit `c92259f` (sao chép, không dùng subtree; repo này bắt đầu lịch sử
> mới). Profile `noospire` có sẵn chạy đúng các job của bot cũ; `tests/test_parity.py` chứng minh điều đó bằng cách chạy
> song song bot cũ (giữ nguyên trong `tests/fixtures/legacy_local_ci.py`) và bot này.

## An toàn

Code trong PR là code không tin cậy. Máy này còn chạy dịch vụ thật. Mọi đặc tính an toàn của bot noospire đã duyệt đều giữ nguyên:

- **Container.** Mỗi bước chạy trong container `docker --context default` dùng một lần: root chỉ đọc, `--cap-drop ALL`,
  `no-new-privileges`, `--user 1000:1000`, `--pids-limit`, `--memory`, `--cpus`, lệnh `timeout` bên trong container, và
  **chỉ gắn thư mục làm việc** (không có Docker socket, không có thư mục home, không có file env).
- **Không có bí mật trong container.** Không token nào được đưa vào container (cả tham số lẫn biến môi trường). Git và `gh`
  chạy trên máy chủ. Test kiểm tra tham số và môi trường Docker không chứa token.
- **Mạng mặc định là `none`.** Một bước có thể xin `network = "egress"`: khi đó nó dùng **sidecar egress** (danh sách cho phép
  của nftables, không có DNS, chỉ TCP 443 tới địa chỉ công khai của các host trong `[egress].hosts`; dải riêng/CGNAT/loopback bị chặn trước). Trước mỗi bước như vậy bot kiểm tra máy chủ Docker
  (`172.17.0.1:22`) bị từ chối bằng "No route to host".
- **Khóa nặng dùng chung** `~/.cache/tmp/noospire-heavy.lock` (cùng khóa với deploy và các agent khác trên laptop) được giữ
  suốt job; **mỗi lúc chỉ chạy một job** cho tất cả repo.
- **Cổng chặn:** RAM khả dụng ≥ 1200 MiB (nếu không thì job được hoãn sang chu kỳ sau, không tính là lỗi); đĩa trống ≥ 8 GB
  và 200.000 inode mới bắt đầu; job đang chạy bị dừng khi dưới 5 GB / 100.000 inode (kiểm tra mỗi 2 giây).
- **Giới hạn thời gian:** mỗi bước (mặc định 45 phút, theo file job hoặc mức trần của máy) và mỗi job (90 phút, không tính thời gian chờ khóa).
- **Không bao giờ dùng bản checkout đang chạy.** Mỗi repo có một mirror bare riêng của bot và một worktree detached mới cho
  mỗi commit, xóa sau job. Mọi file bot đọc từ repo (`.noosforge-ci.toml`, các pin requirements) đều lấy từ git object;
  symlink bị từ chối; mọi lệnh git đều được cô lập (không đọc cấu hình git của người dùng/hệ thống, không hook, không LFS filter, không hỏi).
- **Bot chỉ ghi lên GitHub: status** (hoặc check run ở chế độ App) **và, nếu bạn bật theo từng repo, một comment tóm tắt**
  được sửa tại chỗ. Bot không push, merge, đóng, gắn nhãn hay đổi bất cứ thứ gì khác.
- **An toàn cho PR:** chỉ chạy PR có nhánh nguồn nằm **trong chính repo đó** (không bao giờ chạy PR từ fork), và chỉ của tác giả
  có quyền ghi (`OWNER`/`MEMBER`, `COLLABORATOR` có quyền `write`/`maintain`/`admin`, hoặc bot trong danh sách cho phép như
  `dependabot[bot]`). Job lấy từ `.noosforge-ci.toml` của **nhánh mặc định**, không bao giờ từ PR, nên PR không thể đổi
  những kiểm tra nào được chạy. Nếu PR sửa file đó (hoặc file trong `watch` như `package.json`), status sẽ nói rõ.
- **Che token.** Token (GitHub, npm, AWS, JWT, header `Authorization:`, URL dạng `user:pass@`, giá trị `*_TOKEN=`/`password=`,
  khóa riêng, và mọi bí mật bot đang giữ trong bộ nhớ) bị che trước khi vào file log, status hoặc trang trạng thái.
- **Không bao giờ chạy cạnh bot cũ, không chạy hai bản.** `run-once`, `daemon`, `check` và `release-check` (không phải `--dry-run`) từ chối
  khởi động khi `noospire-local-ci.service` đang chạy hoặc có tiến trình chạy `local_ci.py`; `check-config` báo đó là lỗi.
  Bản thứ hai trên cùng `data_dir` bị từ chối (`flock` trên `data_dir/instance.lock`). Không có công tắc nào để bỏ qua hai điều này.
- **Quyền tin cậy được kiểm tra lại.** Quyền của collaborator chỉ được nhớ tối đa 300 giây và lỗi API không bao giờ được nhớ: lỗi nghĩa
  là "chưa biết", PR bị bỏ qua ở lượt đó và không đăng gì. Ngay trước khi code của PR được checkout (sau khi chờ khóa và bộ nhớ),
  PR được đọc lại không dùng cache: còn mở, cùng head, cùng repo, tác giả vẫn được phép. Nếu có gì đổi, job bị bỏ lặng lẽ và lượt sau
  sẽ xếp head hiện tại.
- **Không đụng vào bot cũ.** Tên container (`nfci-…`) và nhãn (`noosforge-ci=1`) khác bot cũ, và cấu hình từ chối `data_dir`
  trùng với `~/.local/share/noospire/local-ci` hoặc `~/.cache/noospire-ci`.

Rủi ro còn lại giống bot cũ và đã nêu trong README của nó: danh sách egress hoạt động theo địa chỉ CDN (một site khác sau
cùng địa chỉ CDN vẫn tới được bằng IP, nhưng không có DNS và không có gì nhạy cảm được gắn vào); PR vẫn có thể sửa test và
script *của chính nó*, nên cần người đọc diff; bind mount không có hạn mức đĩa cứng (bot dừng job khi đĩa trống giảm).

## Cấu hình máy chủ

`~/.config/noosforge-ci/config.toml` (ví dụ đủ khóa: [config/config.example.toml](../config/config.example.toml);
khóa lạ là lỗi):

| Bảng | Khóa |
| --- | --- |
| `[bot]` | `interval`, `data_dir` (mặc định `~/.local/share/noosforge-ci`), `tmpdir`, `log_days`, `gh`, `docker`, `git` |
| `[serve]` | `port` (địa chỉ bind luôn là 127.0.0.1) |
| `[limits]` | `memory`, `cpus`, `pids`, `step_timeout`, `job_timeout`: giá trị mặc định **và** mức tối đa mà file job của repo được xin |
| `[gates]` | `lock_file`, `lock_wait`, `mem_need_mb`, `mem_wait_max`, `min_free_gb`, `kill_free_gb`, `min_free_inodes`, `kill_free_inodes` |
| `[egress]` | `hosts`, `image`, `bridge_probe`, `probe_image`, `allow_unpinned_images` |
| `[github_app]` | tùy chọn, xem bên dưới |
| `[notify]` | tùy chọn: `telegram_token_file`, `telegram_chat`, `webhook_url_file`, `webhook_format` (`json`/`discord`/`slack`), `pull_requests` (mặc định `false`), xem [Báo tin](#báo-tin) |
| `[[repo]]` | `name`, `context_prefix`, `profile` (`none`/`noospire`), `job_file`, `comment` (mặc định `false`), `allow_authors`, `default_branch`, `enabled`, `reuse_hours` (mặc định `24`) |

Mỗi repo có thư mục dữ liệu `repos/<owner>__<repo>/{mirror.git,work/,logs/,plans/,state.json}`.
Tên status là `<context_prefix>/<job>` (`local-ci/dash` cho noospire, `noosforge-ci/test` cho repo này).

## File job `.noosforge-ci.toml` (nằm trong repo được kiểm tra)

```toml
version = 1
paths_ignore = ["docs/**", "*.md"]       # thay đổi chỉ chạm các đường dẫn này thì báo success "docs-only change, checks skipped"
watch = ["package.json"]                 # sửa các file này sẽ hiện trong status ("PR edits package.json")

[job.test]
image = "node@sha256:94e2ee3f…"          # ghim theo digest (bắt buộc, trừ khi máy chủ cho phép image không ghim)
commands = [
  { run = "npm ci --no-audit --no-fund", network = "egress" },   # mỗi lệnh là chuỗi hoặc { run, network }
  "npm test",
]
workdir = "apps/web"                     # mặc định "."
paths = ["apps/web/**"]                  # chỉ chạy khi có file đổi khớp (mặc định: luôn chạy)
network = "none"                         # mặc định cho các lệnh: "none" hoặc "egress"
timeout = 1200                           # giây cho mỗi bước; tối đa bằng [limits].step_timeout của máy chủ
memory = "2g"                            # tối đa bằng [limits].memory của máy chủ
cpus = "2"                               # tối đa bằng [limits].cpus của máy chủ
schedule = "daily 03:00"                 # tùy chọn: chạy thêm vào giờ này; "mon 03:00" là mỗi thứ Hai
only_scheduled = true                    # tùy chọn: chỉ chạy lúc đó, không chạy cho commit và PR
```

File được kiểm tra rất chặt: khóa lạ, tên sai, image không ghim, giới hạn vượt mức máy chủ, đường dẫn tuyệt đối hoặc có `..`
đều là lỗi. File sai trên nhánh mặc định cho status `<prefix>/config` ở mức `error` kèm lý do (không bao giờ im lặng cho qua).
Glob: `*` không vượt qua `/`, `**` thì có; vì vậy `*.md` chỉ khớp file ở thư mục gốc.

**Matrix.** Một job, nhiều phiên bản. Mỗi bản là một job riêng với status riêng, ở đây là `test-py312` và `test-py314`:

```toml
[job.test]
commands = ["python -m pytest -q"]
[job.test.matrix]                        # tên = image; tối đa 8
py312 = "python@sha256:…"
py314 = "python@sha256:…"

[job.lib]
image = "python@sha256:…"
matrix = ["core", "web"]                 # hoặc chỉ ghi tên, dùng chung image của job
commands = ["python -m pytest -q tests/{matrix}"]     # {matrix} là tên của bản đang chạy
```

Các bản chạy lần lượt nên thời gian cộng dồn và tính vào `job_timeout`. `check --only test` chạy mọi bản của `test`,
`--only test-py312` chỉ chạy một bản. Đổi một job sang matrix sẽ đổi tên status: nhớ sửa các check bắt buộc trên GitHub.

**Chạy theo lịch.** Job có `schedule` cũng chạy trên commit mới nhất của nhánh mặc định vào giờ đó (giờ của máy chạy bot), dù
không có gì đổi. Nó bắt đầu ở lượt đầu tiên sau giờ hẹn và chờ khóa, chờ RAM như mọi job. Nếu lúc đó máy tắt, bot chạy bù một lần.
Job bot mới thấy lần đầu thì chờ đến giờ kế tiếp. Kết quả ghi lên chính commit đó, và [tin báo](#báo-tin) nêu tên job.
Muốn chạy ngay: `check OWNER/REPO main --only JOB`.

Trên nhánh mặc định, các file đã đổi là của mọi commit kể từ commit main cuối cùng bot đã kiểm tra đầy đủ (khi nó là tổ tiên của head;
nếu không thì chỉ commit head), nên một commit head chỉ sửa docs không thể che một commit code chưa được kiểm tra trước đó.
Nếu đầu vào bắt buộc của profile (ví dụ `runner/requirements.txt`) có trên nhánh mặc định nhưng mất ở head, job báo lỗi
`required file missing: <path>` thay vì báo "bỏ qua" thành công.

Repo **không có** `.noosforge-ci.toml` sẽ dùng `job_file` ghi trong cấu hình: một file cùng định dạng, đặt trên máy này
(có sẵn ở [config/jobs](../config/jobs)). File nằm trong repo luôn được ưu tiên. Nếu không có cả hai, bot dùng profile có sẵn (`profile = "noospire"`), hoặc không có job nào
(`profile = "none"`: không đăng gì).

### Không kiểm hai lần cùng một bộ file

Sau khi merge, nhánh mặc định thường có đúng bộ file mà PR vừa được kiểm. Khi đó bot dùng lại kết quả của PR:
`same files as 1a2b3c4d, checked 12min ago: all 5 steps passed in 1522s`. Bot xét riêng từng job, và chỉ dùng lại khi

- cây git giống hệt, tức là không khác một file nào;
- job, giới hạn của máy chủ và mã của chính bot đều như cũ;
- job đó đã **đạt**, cách đây không quá `reuse_hours` giờ (mặc định 24, tối đa 168). Lượt hỏng luôn được kiểm lại.

Kế hoạch release gắn với từng commit nên luôn được dựng lại. Lệnh `noosforge-ci check` luôn chạy thật. Đặt `reuse_hours = 0` cho repo có
job phụ thuộc vào thứ khác ngoài file, ví dụ lịch sử git hoặc một dịch vụ bên ngoài.

### Profile `noospire`

Cùng các job của bot cũ: `local-ci/dash` (Node 24, `apps/dash`: `npm ci`, `typecheck`, vitest ×2 với `--maxWorkers=2`,
build + build:admin) và `local-ci/runner` (Python 3.12: `pip install` requirements của runner cộng pytest đã ghim, rồi
`pytest runner/tests`), cùng image, giới hạn và luật docs-only. Dùng `context_prefix = "local-ci"`.

## release-check (phần CD, làm cho an toàn)

Thêm bảng `[release]` vào file job. Với commit của nhánh mặc định, bot build artifact trong sandbox rồi viết **kế hoạch deploy**:

```toml
[release]
image = "node@sha256:…"
commands = ["npm ci --no-audit --no-fund", "npm run build"]    # chỉ build; lệnh giống deploy bị từ chối
migrations_glob = "backend/migrations/*.sql"
artifacts = ["apps/dash/dist/**"]                              # liệt kê (kích thước + sha256) trong kế hoạch
rollback_prefix = "rollback"
[release.parts]
migrations   = ["backend/migrations/**"]
web_bundles  = ["apps/dash/**"]
runner_image = ["runner/**"]
```

Kế hoạch (JSON trong `plans/<sha>.json`, hiện trên trang trạng thái, tóm tắt trong status `<prefix>/release`) cho biết
phần nào đã đổi kể từ commit release-check trước đó (hoặc `--base`), danh sách migration mới và tổng số, **tên rollback nên
dùng** (`rollback-<ngày>-<sha8>-<phần>`) và các artifact đã build.

**Bot không bao giờ deploy.** Trong bot không có code deploy nào, job release chạy trong cùng sandbox như mọi job khác (không
bí mật, không quyền vào production), và các lệnh như `deploy`, `wrangler`, `git push`, `docker push`, `kubectl`, `ssh` bị
từ chối ngay khi kiểm tra file. Deploy production vẫn là **làm tay và cần chủ sở hữu đồng ý**.

## Báo cáo kết quả

- **Commit status** (mặc định): `pending` → `success`/`failure`/`error`, mô tả cắt ở 140 ký tự, ví dụ
  `step 4/5 failed: npx vitest run … (exit 1, 5 passed, 2 failed) in 150s`. Log đầy đủ ở lại trên máy.
- **Comment tóm tắt** (`comment = true` theo repo, **mặc định tắt**): mỗi PR một comment, tạo một lần rồi sửa tại chỗ, có
  bảng gồm job, kết quả, thời gian, mã log. Không có @-mention, không có nội dung log. Bot chỉ sửa comment bắt đầu bằng
  dấu hiệu của bot *và* do chính tài khoản của bot viết.

## Báo tin

Khi có bảng `[notify]`, bot gửi một tin lúc nhánh mặc định chuyển sang đỏ và một tin lúc xanh lại, qua Telegram, webhook hoặc cả
hai. Lần chạy không làm đổi màu thì không báo, lần xanh đầu tiên cũng vậy. `pull_requests = true` làm tương tự cho từng PR đang mở.

- **Gửi những gì:** tên repo, nhánh hoặc số PR, commit, các kiểm tra lỗi kèm một dòng mô tả (đã che token, mỗi dòng tối đa 200 ký
  tự) và địa chỉ GitHub của commit. Không bao giờ gửi log. Với repo riêng tư, phần chữ này vẫn rời khỏi máy bạn.
- **Bí mật** nằm trong file riêng chỉ mình bạn đọc được (`chmod 600`, nếu không bot sẽ từ chối). Token Telegram và địa chỉ webhook
  không bao giờ hiện trong log hay thông báo lỗi.
- Địa chỉ webhook phải là https (http thường chỉ dùng được với chính máy này), và bot không đi theo chuyển hướng.
- Tin chưa gửi được sẽ được thử lại ở lượt sau. Việc báo tin không bao giờ làm đổi kết quả kiểm tra.
- `json` gửi `{text, repo, target, sha, state, failed: [{check, description}], url}`; `state` là `red` hoặc `green`.

Đặt các file bí mật vào chỗ, chạy `noosforge-ci check-config`, rồi `noosforge-ci notify-test`, sau đó khởi động lại dịch vụ.

## Chế độ GitHub App (tùy chọn, tắt nếu chưa cấu hình)

Khi có App id và **đường dẫn file** khóa riêng, bot báo cáo qua Checks API (check run kèm tóm tắt: job, kết quả, thời gian,
mã log) thay cho status. Bot chỉ đưa đường dẫn cho `openssl dgst -sign` để ký một JWT ngắn hạn; bot không bao giờ đọc, ghi log,
sao chép hay in khóa, và che các token nhận về. Không có `[github_app]` thì dùng status qua `gh`.

Việc chủ sở hữu cần làm:

1. GitHub → *Settings → Developer settings → GitHub Apps → New GitHub App* (cho tổ chức). Đặt tên, bỏ chọn
   *Webhook → Active*. Quyền: **Repository → Checks: Read & write**, **Pull requests: Read**, **Metadata: Read**
   (chỉ thêm **Issues: Read & write** nếu bật `comment`). Chỉ cài cho tổ chức.
2. Ghi lại **App ID**. Bấm *Generate a private key*: một file `.pem` được tải về.
3. Chuyển nó vào `~/.config/noosforge-ci/app-key.pem` và `chmod 600`.
4. *Install App* cho các repo bạn muốn.
5. Thêm vào cấu hình:
   ```toml
   [github_app]
   app_id = 123456
   private_key_file = "~/.config/noosforge-ci/app-key.pem"
   ```
   rồi chạy `noosforge-ci check-config` (chỉ kiểm tra file tồn tại, không đọc nó) và khởi động lại dịch vụ.

Lưu ý: ở chế độ App, kết quả hiện dưới dạng check run mang tên giống các context; branch protection phải yêu cầu đúng các tên đó.
Việc tìm PR vẫn dùng `gh` (chỉ đọc). Chế độ App đã được test với transport GitHub giả, kiểm tra chữ ký bằng `openssl` thật
và API giả; **chưa** thử với GitHub thật.

## Trang trạng thái

`noosforge-ci serve` chỉ bind **127.0.0.1** (không đổi được địa chỉ), chỉ trả lời GET/HEAD (phương thức khác → 405),
kiểm tra header `Host` (chống DNS rebinding), gửi CSP chặt và phục vụ log đã che token.
`/` tổng quan (hàng đợi, đang chạy, kết quả gần đây theo repo), `/repo/<slug>`, `/log/<slug>/<sha>`, `/plan/<slug>/<sha>`,
`/api/status` (JSON), `/healthz`.

## Chuyển từ bot noospire sang bot này

Xem [docs/CUTOVER.md](CUTOVER.md): dừng `noospire-local-ci.service`, cài bot này, theo dõi một chu kỳ, quay lại bằng
cách bật lại unit cũ nếu cần, về sau gỡ `tools/local-ci` khỏi noospire bằng một PR.

## Phát triển

```
./run_tests.sh                      # toàn bộ unit test: GitHub API giả, docker giả trên PATH, không mạng, không Docker thật
python3 -m unittest tests.test_parity -v
# một lần chạy thử Docker thật (tùy chọn: alpine echo, --network none, 256m), dưới khóa dùng chung, cần ≥ 1200 MiB trống:
flock ~/.cache/tmp/noospire-heavy.lock python3 tests/smoke_docker.py
```

Repo tự kiểm tra bằng [.noosforge-ci.toml](../.noosforge-ci.toml) của chính nó (các test không cần `git`; chạy `./run_tests.sh` để có bộ test đầy đủ).
Cập nhật image đã ghim: pull, đọc digest (`docker --context default image inspect <tag> --format '{{index .RepoDigests 0}}'`),
sửa file job / `jobfile.py`, chạy `selftest-net` và một lần `check … --dry-run --full`.
