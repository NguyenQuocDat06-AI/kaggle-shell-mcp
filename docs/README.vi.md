# kaggle-shell-mcp (`kgsh`) — Tài liệu Tiếng Việt

**Biến GPU Kaggle 12h miễn phí thành hệ thống Multi-Slot Live Terminal, File Manager 2 cột 60-FPS & Offline Competition Runner cho AI Agent qua MCP.**

[**English README**](../README.md) · [**Architecture**](../ARCHITECTURE.md) · [**Changelog**](../CHANGELOG.md) · [**Contributing**](../CONTRIBUTING.md)

---

## Ảnh chụp thực tế giao diện Rust TUI (`kgsh ui`)

### `F1` Cockpit — Shell trực tiếp, Telemetry GPU & Live Job Logs
Theo dõi theo thời gian thực mọi lệnh `[mcp]` do AI Agent thực thi song song với lệnh `[tui]` của bạn, % GPU/VRAM/RAM/Disk, output vòng lặp đang chạy và log tiến trình train.

![F1 Cockpit — Live Shell, Telemetry GPU và Live Job Logs](./assets/cockpit.svg)

### `F2` Dual-Panel File Manager & Code Preview Drawer
Quản lý song song thư mục Local (`Trái`) ⇄ Kaggle (`Phải`: `/kaggle/working`, `/kaggle/input`, `/tmp`) với phím điều hướng `←`/`→` kiểu Yazi nhớ vị trí con trỏ, cột `DU%`, multi-select, clipboard (`c`/`x`/`p`), `t` đồng bộ và `v` xem trước code.

![F2 Dual-Panel File Manager và Preview Drawer](./assets/dual_files.svg)

<details>
<summary><strong>Xem thêm ảnh: Soạn thảo & Bôi chọn văn bản sạch · Quản lý Slot & Weekly Quota</strong></summary>

#### Trình sửa file (`Enter` / `→` 2 lần) — Bôi chọn bằng `Shift` / `Ctrl+Shift` & Chuột
Khi kéo chuột hoặc giữ `Shift` / `Ctrl+Shift` + mũi tên, trình soạn thảo và các vùng xem log/shell chỉ bôi & copy đúng **nội dung code/text sạch** — không dính nhãn `Path :`, cột số dòng `1 │ ` hay ký tự viền `│`.

![Remote File Editor với bôi chọn nội dung sạch](./assets/editor_selection.svg)

#### Workers, Cluster & Quota (`Ctrl+W` / `F5`)
Xem số giờ Quota GPU (30h) & TPU (20h) hàng tuần, chuyển đổi / tắt các slot chạy song song và khởi chạy máy ảo từ Boot Profiles đã lưu.

![Modal Workers, Cluster và Weekly Quota](./assets/workers_quota.svg)

</details>

---

## Cài đặt nhanh cho người mới (Không cần cài Rust)

### 1. Gắn cho AI Agent qua `uvx` (Claude Desktop / Cursor / Windsurf / Antigravity)

```json
{
  "mcpServers": {
    "kgsh": {
      "command": "uvx",
      "args": ["--from", "kaggle-shell-mcp", "kgsh"],
      "env": {
        "KAGGLE_USERNAME": "ten_tai_khoan_kaggle",
        "KAGGLE_KEY": "KGAT_token_cua_ban"
      }
    }
  }
}
```

### 2. Cài CLI, cấu hình 1 lệnh & mở ngay Rust TUI (`pip` / `uv`)

```powershell
pip install kaggle-shell-mcp
# hoặc: uv tool install kaggle-shell-mcp
```

Chạy trình cài đặt nhanh (hoặc điền `KAGGLE_USERNAME` / `KAGGLE_KEY` vào `.env` / `~/.kaggle/kaggle.json`):

```powershell
# 1. Cài đặt token & xác thực trực tiếp (hỗ trợ KGAT_... hoặc legacy key)
kgsh init

# 2. Chẩn đoán 8 lớp không tốn Quota GPU (Python/SDK, Auth, Quota, Comp, Network, GitHub, TUI, Orphan GPU)
kgsh doctor

# 3. Tự động gắn MCP + tạo hướng dẫn AI Agent cho Claude / Cursor / Windsurf / Codex / Antigravity
kgsh setup cursor --with-skill   # hoặc: claude, windsurf, codex, antigravity (--dry-run để xem trước)

# 4. Mở màn hình TUI Rust 60-FPS (lần đầu tự tải binary kgsh-tui dựng sẵn + kiểm tra SHA-256 Fail-Closed)
kgsh ui
```

### Điểm mới nổi bật trong bản `v1.2.0`
- **Transport không cần Cloudflare & Smart Queue Auto-Retry (`--transport`, `--queue-timeout`, `--queue-retries`)**:
  - Hỗ trợ 4 transport linh hoạt (`--transport auto|direct|cloudflare|tailscale|iroh` hoặc biến môi trường `KGSH_TRANSPORT`): **`direct`** (~12s kết nối thẳng Interactive Kernel Session qua Kaggle Jupyter Proxy, hủy gọn bằng `cancel_kernel_session` khi `kgsh down`), **`cloudflare`** (mặc định 12h chạy nền không cần giám sát), **`tailscale`** (12h chạy nền qua `tailscaled` userspace), và **`iroh`** (12h P2P `dumbpipe` + khung bắt tay xác thực `[kgsh-hs1]` qua Host SSE).
  - *Lưu ý:* dùng `--transport direct` để thử nghiệm tương tác nhanh (~12s); dùng `cloudflare`, `tailscale`, `iroh`, hoặc `batch-run` cho các phiên train chạy nền **12 giờ** không cần mở máy.
  - **Smart Queue Auto-Retry** (`--queue-timeout`, `--queue-retries <= 3`) tự hủy và đẩy lại kernel bị kẹt ở hàng đợi `QUEUED`.
- **Bộ công cụ CLI hằng ngày (`kgsh.toml`, `run`, `watch`, `forward`, `gc`, `clean`)**:
  - Cấu hình dự án tập trung trong `kgsh.toml` (kèm cảnh báo lệch `spec_hash` & lọc `.kgshignore` luôn chặn tuyệt đối `.env*`/`kaggle.json`/khóa bí mật kể cả khi có `!*.env`).
  - `kgsh run <train.py|notebook.ipynb|cmd>` tự boot/tái sử dụng slot, nạp RAM secrets, đồng bộ delta chỉ những file thay đổi (`/fs/manifest`), chạy cả notebook `.ipynb` (`--nb-out`), tự kéo kết quả (`--pull`), tự tắt tiết kiệm GPU (`--down`) và thông báo khi xong (`--notify`).
  - `kgsh watch` tự đồng bộ delta khi lưu file; `kgsh forward` chuyển tiếp HTTP loopback kép (`127.0.0.1`/`localhost`/`::1`, chặn cổng nội bộ `8765`) cho TensorBoard/Gradio/vLLM; `kgsh clean` dọn cache `/tmp/kgsh_cache/{pip,hf,torch}`; `kgsh gc [--apply]` dọn an toàn kernel/dataset tạm do `kgsh` tạo (mặc định `dry-run`, bảo vệ tuyệt đối tài nguyên đang chạy & của người dùng).
- **Chuẩn MCP 2026 (17 Tools · 3 Resources · 3 Prompts) & Submission Gatekeeper**:
  - Bổ sung `fs_inspect` (`list`, `read` kèm `sha256`, `inspect`, `find`, `du`), `kaggle_hub` (tìm dataset/model/comp, xem leaderboard & số lượt nộp trong ngày), `kaggle_submit` (bảo vệ bởi **Submission Gatekeeper** kiểm tra CSV chống NaN/Inf/rỗng/file bí mật & chặn dùng lượt nộp cuối cùng trong ngày trừ khi bật `allow_last_submission=True`), và mở rộng `fs_sync` với `patch_text` (khóa lạc quan SHA-256 trả HTTP `409` nếu lệch) và `publish_dataset` (đẩy thẳng từ VM lên GCS bằng presigned URL mà không cần để khóa Kaggle trên VM).
  - Thêm 3 MCP Resources không tốn mạng & không lộ bí mật (`kgsh://sessions`, `kgsh://quota`, `kgsh://project`), 3 MCP Prompts (`kgsh_debug_oom`, `kgsh_train_and_monitor`, `kgsh_competition_submit`), và `kgsh setup <client> --with-skill`.
- **Rust TUI v1.2 Cockpit (`kgsh-tui 1.2.0`) & Cảnh báo cgroup RAM 88%**:
  - Bổ sung **Tab `3 Quick Attach`** trong modal Workers (`Ctrl+W`), chọn **Transport & Queue Retry (`sec/try`)** trong Tab `2 Boot`, biểu đồ **Loss Sparkline** trực tiếp trên khung Logs, **Co-Pilot Split Shell** (`Alt+1` Tổng hợp / `Alt+2` Người dùng / `Alt+3` Agent MCP trực tiếp), và cảnh báo tự động **Disk `>= 85%` / cgroup RAM `>= 88%`** (`RAM_BRAKE_WARNING`, tùy chọn webhook `KGSH_WEBHOOK_URL` trong RAM Vault).

| Transport | Thời gian khởi động | Thời lượng / Chế độ | Cần Cloudflare? | Phù hợp nhất cho |
| :--- | :--- | :--- | :--- | :--- |
| **`direct`** | **~12s** | Phiên Interactive Session (`cancel_kernel_session` khi tắt) | **Không** (Kaggle Proxy) | Debug tương tác nhanh, REPL, `kgsh run` lặp nhanh |
| **`cloudflare`** *(mặc định `auto`)* | ~45–90s | **12h chạy nền** (`8h40m` TPU) | Có (QUIC -> HTTP/2) | Train dài không cần giám sát, không cần cấu hình |
| **`tailscale`** | ~45–90s | **12h chạy nền** (`8h40m` TPU) | **Không** (`TS_AUTHKEY`) | Train dài qua mạng riêng Tailscale |
| **`iroh`** | ~45–90s | **12h chạy nền** (`8h40m` TPU) | **Không** (`dumbpipe` P2P + `[kgsh-hs1]`) | Train dài P2P không cần Cloudflare/Tailscale |
| **`batch-run`** *(offline)* | ~45–90s | **12h chạy nền** khóa mạng (`enable_internet=False`) | **Không** (Host SSE) | GPU thi đấu khóa mạng (`L4x4`, `RTX Pro 6000`, `TPU`) |

### 3. Build từ mã nguồn GitHub (Dành cho developer)

```powershell
git clone https://github.com/NguyenQuocDat06-AI/kaggle-shell-mcp.git
cd kaggle-shell-mcp
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
cargo build --release --manifest-path tui/Cargo.toml
.\.venv\Scripts\kgsh ui
```

---

## Phím tắt cốt lõi trong `kgsh ui`

| Ngữ cảnh | Phím / Chuột | Chức năng |
| :--- | :--- | :--- |
| **Toàn cục** | `F1` / `F2` / `F3` / `F4` | Chuyển nhanh Preset: `Cockpit` · `Dual Files` · `Jobs & GPU` · `Kaggle Hub` |
| | `Tab` / `Alt+←` `Alt+→` | Đổi focus panel `TRÁI <-> PHẢI` |
| | `Ctrl+W` / `F5` / `Ctrl+K` / `?` | Quản lý Slot (`Tab 2` Boot/Transport/Queue Retry, `Tab 3` Quick-Attach) & Quota / Command Palette / Trợ giúp |
| | `z` / `m` / `a` / `T` / `Esc` | Phóng to 100% panel / Đổi nội dung panel / Menu ngữ cảnh / Telemetry (`Disk>=85%`, `RAM>=88%`) / Hủy truyền file |
| | `F8` | Bật/tắt chế độ chuột TUI để bôi đen native của Windows Terminal |
| **Chọn & Copy** | `Shift` / `Ctrl+Shift` + `↑↓←→` | Bôi chọn văn bản sạch trong `FileEditor`, `Shell`, `Logs`, `PreviewDrawer` & ô nhập |
| | Kéo chuột trái | Bôi và tự copy nội dung sạch (tự cắt viền `│` và số dòng) |
| **Editor v2** | `Ctrl+Z` / `Ctrl+Y` (`Ctrl+Shift+Z`) | Hoàn tác / Làm lại (lịch sử 100 bước; chuẩn độ rộng Unicode cho tiếng Việt & CJK) |
| | `Ctrl+F` · `Enter` / `F3` · `Shift+F3` | Mở thanh Tìm kiếm · Khớp kế tiếp · Khớp trước (`Esc` đóng thanh Tìm kiếm trước) |
| **Co-Pilot Shell (`F1`)** | `Alt+1` / `Alt+2` / `Alt+3` | Đổi chế độ Shell: `Unified` / `Human` / `Agent Live (MCP)` (khung Jobs vẽ biểu đồ Loss Sparkline) |
| | `i` / `Enter` · `:run <lệnh>` · `Alt+Enter` | Vào chế độ gõ lệnh · Chạy vòng lặp `for`/train stream output trực tiếp |
| **Files (`F2`)** | `←` / `→` · `Enter` · `v` | Lên thư mục cha (nhớ con trỏ) / Vào thư mục hoặc Preview (2× mở Editor) / Drawer |
| | `Space` / `Shift+A` / `t` / `c` `x` `p` | Đánh dấu / Chọn hết / Truyền phân mảnh có tiến trình `MB/%` / Clipboard chéo |
| | `n` / `N` / `R` / `d` / `/` / `u` / `Shift+X` | Tạo file / Tạo thư mục / Đổi tên / Xóa (2×) / Tìm kiếm / `DU%` / Chạy script xem Live Logs |

---

## Quy trình mẫu (Direct ~12s, `kgsh run`, `watch`, `forward`, `gc` & Competition)

```powershell
# 1. Boot nhanh ~12s không cần Cloudflare & chạy script/notebook với delta sync + tự tắt
kgsh up -s 1 --transport direct
kgsh run train.py --pull .\outputs --down --notify -- --epochs 5
kgsh run experiment.ipynb --nb-out executed.ipynb -s 1

# 2. Theo dõi tự đồng bộ delta, chuyển tiếp TensorBoard (loopback) & dọn dẹp an toàn
kgsh watch . /kaggle/working/my_app -s 1 --interval 0.8
kgsh forward 6006 -s 1
kgsh clean -s 1
kgsh gc                     # Xem trước dry-run; thêm --apply để xóa tài nguyên tạm của kgsh

# 3. Chạy song song 2 máy T4x2 12h chạy nền (có Smart Queue Auto-Retry & RAM secrets)
kgsh up -s 1,2 --transport cloudflare --queue-timeout 180 --queue-retries 3
kgsh secret set --from-env WANDB_API_KEY -s 1
kgsh spawn -s 1 --gpus 0 "python my_app/train.py --seed 1" --name s1g0
kgsh spawn -s 1 --gpus 1 "python my_app/train.py --seed 2" --name s1g1
kgsh down -s all

# 4. Gắn vào Kaggle Interactive Notebook đang mở (hoặc Ctrl+W -> Tab 3 Quick Attach trong TUI)
kgsh attach "https://<proxy-host>/k/<id>/<token>/proxy" -s 1
kgsh ui -s 1
kgsh down -s 1

# 5. Đẩy chạy Competition khóa mạng (L4x4 / RTX Pro 6000) & đọc live log qua Host SSE
kgsh wheels peft bitsandbytes --slug lora --py 312
kgsh batch-run "torchrun --nproc_per_node=4 train.py" --path .\solution -a rtx6000 --comp ten-cuoc-thi --wheels ten_ban/kgsh-wheels-lora
kgsh batch-logs -s batch-1 --tail 80
```
