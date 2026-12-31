<a id="top"></a>

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Noosforge-Laboratory/.github/main/profile/assets/logo-dark.png">
  <img src="https://raw.githubusercontent.com/Noosforge-Laboratory/.github/main/profile/assets/logo-light.png" alt="Noosforge" width="96">
</picture>

<h1>noosforge-ci</h1>

<p><b>Bot kiểm tra CI tự host cho nhiều repo GitHub</b></p>

<p>Chạy các bước kiểm tra trong container Docker bị khóa chặt trên một máy Linux,<br>rồi báo kết quả bằng commit status. Không cần GitHub Actions.</p>

<p>
<img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+">
<img src="https://img.shields.io/badge/dependencies-standard_library_only-30302f?style=flat-square" alt="dependencies standard library only">
<img src="https://img.shields.io/badge/Docker-sandbox-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker sandbox">
<img src="https://img.shields.io/badge/GitHub-commit_statuses-181717?style=flat-square&logo=github&logoColor=white" alt="GitHub commit statuses">
<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-2EAD33?style=flat-square" alt="license Apache-2.0"></a>
</p>

<p>
<a href="#cài-đặt"><b>Cài đặt</b></a> · <a href="#cách-dùng"><b>Cách dùng</b></a> · <a href="#kiến-trúc"><b>Kiến trúc</b></a> · <a href="docs/REFERENCE.vi.md"><b>Tham khảo</b></a> · <a href="#tài-liệu"><b>Tài liệu</b></a> · <a href="README.md"><b>English</b></a>
</p>

</div>

---

> **Trạng thái:** v0.1. Chế độ GitHub App mới được test với GitHub giả lập, chưa thử với GitHub thật.

> **Tác giả:** Nguyễn Huỳnh Đăng Nhựt ([@nhdnhut](https://github.com/nhdnhut))

> **Vì sao làm**
>
> Nhiều dự án của Noosforge cần kiểm tra ở mọi pull request, nhưng không muốn tốn phút Actions hay vướng thanh toán. Bot này làm việc đó trên một máy có sẵn, và coi code trong PR là code không tin cậy.

![Trang trạng thái: commit đã kiểm tra, kết quả và log của nhiều repo](docs/images/status-page.png)

Ảnh chụp thật trang trạng thái, với kết quả của các repo Noosforge.

## Tính năng

| Phần | Làm được gì |
|---|---|
| **Nhiều repo** | Theo dõi PR đang mở và nhánh mặc định của từng repo đã cấu hình |
| **File job** | Mỗi repo ghi các bước kiểm tra trong `.noosforge-ci.toml`. Repo chưa có file này thì bot dùng file đặt trên máy của nó; ví dụ ở [config/jobs](config/jobs) |
| **Matrix** | Một job chạy với nhiều phiên bản, ví dụ Python 3.12 và 3.14, mỗi bản một kết quả riêng |
| **Chạy theo lịch** | Một job có thể chạy thêm mỗi ngày hoặc mỗi tuần vào giờ đã định, ví dụ để phát hiện thư viện mới làm hỏng |
| **Sandbox** | Container dùng một lần, root chỉ đọc, không có bí mật, mặc định không có mạng |
| **Báo kết quả** | Commit status, hoặc check run của GitHub App nếu bạn bật |
| **Báo tin** | Telegram hoặc webhook (Discord, Slack, JSON) khi kiểm tra chuyển sang đỏ và khi xanh lại; mặc định tắt |
| **Trang trạng thái** | Hàng đợi, job đang chạy, kết quả và log; chỉ đọc |
| **`release-check`** | Build nhánh mặc định và viết kế hoạch deploy. Bot **không bao giờ tự deploy** |

## Kiến trúc

```mermaid
flowchart LR
  gh["GitHub<br/>PR, nhánh mặc định"] -- "gh" --> bot["Bot"]
  bot --> tree["Worktree riêng cho mỗi commit"]
  tree --> box["Container bị khóa"]
  box -- "chỉ khi bước cần mạng" --> eg["Egress sidecar"]
  bot -- "commit status" --> gh
  bot --> page["Trang trạng thái<br/>127.0.0.1"]
```

| Lớp | Cách làm |
|---|---|
| Bot | Python 3.11 trở lên, chỉ dùng thư viện chuẩn |
| GitHub | Lệnh `gh` đã đăng nhập, hoặc GitHub App |
| Mã nguồn | Mirror bare riêng của bot, một worktree mới cho mỗi commit |
| Sandbox | Docker, mỗi lúc một job |
| Mạng | Danh sách cho phép của nftables, chỉ TCP 443 |

## Cài đặt

Repo này không tự cài gì. Dịch vụ chạy một **bản sao** của bot.

```
sh install.sh                      # từ chối nếu có thay đổi chưa commit; chép thư mục làm việc thành một phiên bản MỚI trong ~/.local/share/noosforge-ci/bin/versions/ rồi đổi symlink `current`
mkdir -p ~/.config/noosforge-ci
cp config/config.example.toml ~/.config/noosforge-ci/config.toml    # rồi sửa
python3 ~/.local/share/noosforge-ci/bin/current/noosforge-ci check-config
```

Chỉ khi bạn quyết định (xem [docs/CUTOVER.md](docs/CUTOVER.md) khi thay bot noospire):

```
mkdir -p ~/.config/systemd/user && cp deploy/noosforge-ci.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now noosforge-ci.service
journalctl --user -u noosforge-ci -f
# trang trạng thái (tùy chọn): chép deploy/noosforge-ci-serve.service tương tự; enable --now noosforge-ci-serve.service
```

Mỗi lần cài là một thư mục mới `bin/versions/<giờ>-<commit>` và đổi `bin/current` một cách nguyên tử; giữ ba phiên bản mới nhất,
nên các file phụ mà daemon đang chạy đã gắn vào không bao giờ biến mất. **Dịch vụ đang chạy vẫn dùng phiên bản của nó cho đến khi
khởi động lại: chạy `systemctl --user restart noosforge-ci.service` sau mỗi lần cài.** Cài không cần remote git.

Có thể siết unit thêm (`ProtectSystem=strict` cùng `ReadWritePaths=` cho thư mục dữ liệu, thư mục tmp và file khóa), nhưng việc này
**chưa được thử** và không bật sẵn; hãy tự thử trên máy bạn trước khi dựa vào, vì `gh`, `docker` và `git` cần cấu hình và socket riêng.

Cần: `git`, `docker` (context `default`), `gh` đã đăng nhập có quyền đọc repo và ghi status, các image đã ghim digest có sẵn
trên máy (pull một lần), image sidecar egress (xem `[egress].image`), và `openssl` cho chế độ App.

## Cách dùng

```
noosforge-ci [--config FILE] run-once [--repo OWNER/REPO] [--dry-run]   # kiểm tra mọi head chưa kiểm tra rồi thoát
noosforge-ci daemon [--dry-run]                                         # lặp run-once mỗi [bot].interval (unit systemd chạy lệnh này)
noosforge-ci serve [--port N]                                           # trang trạng thái chỉ đọc trên 127.0.0.1
noosforge-ci status                                                     # kết quả gần đây theo repo
noosforge-ci check OWNER/REPO <sha|PR#|main> [--full] [--only JOB] [--dry-run]
noosforge-ci release-check OWNER/REPO [--base SHA] [--dry-run]          # build main và viết kế hoạch deploy
noosforge-ci check-config                                               # kiểm tra cấu hình, không đổi gì
noosforge-ci notify-test                                                # gửi một tin thử tới mọi kênh đã cấu hình
noosforge-ci selftest-net                                               # chứng minh luật mạng của sandbox (giữ khóa nặng)
```

`--dry-run` không đăng gì (không status, check run hay comment) và không ghi trạng thái; log vẫn được ghi. Đường dẫn cấu hình
mặc định là `~/.config/noosforge-ci/config.toml`.

## Giới hạn

- Máy phải bật và có Docker. Mỗi lúc chỉ chạy một job.
- Không chạy PR từ fork.
- PR vẫn có thể sửa test và script của chính nó, nên cần người đọc diff.
- Danh sách mạng hoạt động theo địa chỉ CDN: một site khác sau cùng địa chỉ vẫn tới được bằng IP.
- Không có hạn mức đĩa cứng cho mỗi job; bot dừng job khi đĩa trống giảm thấp.

## Tài liệu

| Tài liệu | Nội dung |
|---|---|
| [Tham khảo](docs/REFERENCE.vi.md) | An toàn, cấu hình, file job, release-check, chế độ GitHub App, trang trạng thái, phát triển |
| [Chuyển từ bot noospire](docs/CUTOVER.md) | Các bước thay bot cũ |
| [config.example.toml](config/config.example.toml) | Ví dụ đủ mọi khóa |
| [Nhật ký thay đổi](CHANGELOG.md) | Thay đổi ở từng phiên bản (tiếng Anh) |

## Đóng góp

Đọc [hướng dẫn đóng góp](https://github.com/Noosforge-Laboratory/.github/blob/main/CONTRIBUTING.vi.md).

Chạy `./run_tests.sh` trước khi mở pull request. Test dùng GitHub và Docker giả, không cần mạng.

## Bảo mật

Code trong PR là code không tin cậy. Đọc [phần An toàn](docs/REFERENCE.vi.md#an-toàn) trước khi cài. Vui lòng không mở issue công khai cho lỗi bảo mật. Đọc [chính sách bảo mật](https://github.com/Noosforge-Laboratory/.github/blob/main/SECURITY.md) (tiếng Anh).

## Giấy phép

[Apache-2.0](LICENSE).

---

<p align="center"><sub>Thực hiện bởi <b><a href="https://github.com/Noosforge-Laboratory">Noosforge</a></b> · <a href="#top">Về đầu trang ↑</a></sub></p>
