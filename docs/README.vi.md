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

# 3. Tự động gắn MCP vào Claude / Cursor / Windsurf / Codex / Antigravity (có backup an toàn)
kgsh setup cursor        # hoặc: claude, windsurf, codex, antigravity (--dry-run để xem trước)

# 4. Mở màn hình TUI Rust 60-FPS (lần đầu tự tải binary kgsh-tui dựng sẵn + kiểm tra SHA-256 Fail-Closed)
kgsh ui
```

### Điểm mới nổi bật trong bản `v1.1.0`
- **Cài đặt 1 lệnh & Chẩn đoán 8 lớp (`kgsh init` / `doctor` / `setup`)**: Tự nhận diện username từ token `KGAT_...`, lưu `.env` an toàn (`0600`), kiểm tra toàn diện 8 tầng môi trường không tốn GPU và tự gắn cấu hình MCP cho 5 AI Client phổ biến.
- **Gắn trực tiếp vào Kaggle Interactive Notebook đang mở (`kgsh attach` & MCP `kaggle_attach` — 14 công cụ MCP)**: Cắm trực tiếp URL Jupyter Proxy của notebook đang chạy vào một slot (`kgsh attach <url> -s 1`) qua kết nối TLS WebSocket IP-pinned chống SSRF, hiển thị huy hiệu `[ATTACHED]` trên TUI, và `kgsh down` chỉ tách kết nối an toàn mà không xóa notebook. Toàn bộ **14 MCP tools** hỗ trợ chuẩn **MCP 2026 `ToolAnnotations`** + tiến độ trực tiếp (`ctx.report_progress`) cho `kaggle_up`.
- **Truyền tải phân mảnh đa GB có SHA-256 & Két bí mật trên RAM (`SecretsVault`)**: Đẩy/kéo file lớn ổn định qua tunnel bằng từng mảnh `16 MiB` kiểm tra `SHA-256` (`/fs/upload_chunk`, `/fs/download_range`, hỗ trợ tar streaming tới `20 GiB`) kèm thanh tiến trình `MB / tổng (%)` và bấm `Esc` hủy tức thì trong TUI. Nạp khóa API (`WANDB_API_KEY`, `HF_TOKEN`, ...) trực tiếp vào RAM worker qua `kgsh secret set/list/clear` — không bao giờ ghi xuống ổ đĩa và tự động che (redact) trong log/output.
- **TUI phản hồi tức thì (`bridge.py --daemon`) & Trình soạn thảo Editor v2**: Sidecar NDJSON-RPC giữ sẵn tiến trình Python giúp thao tác Kaggle Hub/Quota/Boot giảm xuống dưới 100ms; `FileEditor` bổ sung **Undo/Redo** (`Ctrl+Z` / `Ctrl+Y` / `Ctrl+Shift+Z`), **Tìm kiếm Unicode** (`Ctrl+F`, `Enter`/`F3`, `Shift+F3`), và tính toán độ rộng hiển thị chuẩn `unicode-width` cho dấu tiếng Việt & ký tự CJK.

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
| | `Ctrl+W` / `F5` / `Ctrl+K` / `?` | Quản lý Slot (`[ATTACHED]`) & Quota / Boot Profiles / Command Palette / Trợ giúp |
| | `z` / `m` / `a` / `T` / `Esc` | Phóng to 100% panel / Đổi nội dung panel / Menu ngữ cảnh / Telemetry / Hủy truyền file |
| | `F8` | Bật/tắt chế độ chuột TUI để bôi đen native của Windows Terminal |
| **Chọn & Copy** | `Shift` / `Ctrl+Shift` + `↑↓←→` | Bôi chọn văn bản sạch trong `FileEditor`, `Shell`, `Logs`, `PreviewDrawer` & ô nhập |
| | Kéo chuột trái | Bôi và tự copy nội dung sạch (tự cắt viền `│` và số dòng) |
| **Editor v2** | `Ctrl+Z` / `Ctrl+Y` (`Ctrl+Shift+Z`) | Hoàn tác / Làm lại (lịch sử 100 bước; chuẩn độ rộng Unicode cho tiếng Việt & CJK) |
| | `Ctrl+F` · `Enter` / `F3` · `Shift+F3` | Mở thanh Tìm kiếm · Khớp kế tiếp · Khớp trước (`Esc` đóng thanh Tìm kiếm trước) |
| **Shell (`F1`)** | `i` / `Enter` · `:run <lệnh>` · `Alt+Enter` | Vào chế độ gõ lệnh · Chạy vòng lặp `for`/train stream output trực tiếp |
| **Files (`F2`)** | `←` / `→` · `Enter` · `v` | Lên thư mục cha (nhớ con trỏ) / Vào thư mục hoặc Preview (2× mở Editor) / Drawer |
| | `Space` / `Shift+A` / `t` / `c` `x` `p` | Đánh dấu / Chọn hết / Truyền phân mảnh có tiến trình `MB/%` / Clipboard chéo |
| | `n` / `N` / `R` / `d` / `/` / `u` / `Shift+X` | Tạo file / Tạo thư mục / Đổi tên / Xóa (2×) / Tìm kiếm / `DU%` / Chạy script xem Live Logs |

---

## Quy trình mẫu (Multi-GPU, Attach Notebook, Secrets RAM & Competition)

```powershell
# 1. Chạy song song 2 máy T4x2 (4 GPU = 60 GB VRAM), nạp secret trên RAM & chia experiment
kgsh up -s 1,2
kgsh secret set --from-env WANDB_API_KEY -s 1
kgsh secret list -s 1
kgsh push .\my_app /kaggle/working -s 1
kgsh push .\my_app /kaggle/working -s 2
kgsh spawn -s 1 --gpus 0 "python my_app/train.py --seed 1" --name s1g0
kgsh spawn -s 1 --gpus 1 "python my_app/train.py --seed 2" --name s1g1
kgsh secret clear -s 1
kgsh down -s all

# 2. Gắn vào Kaggle Interactive Notebook đang mở (không tốn thêm slot commit, tách an toàn)
kgsh attach "https://<proxy-host>/k/<id>/<token>/proxy" -s 1
kgsh ui -s 1
kgsh down -s 1

# 3. Đẩy chạy Competition khóa mạng (L4x4 / RTX Pro 6000) & đọc live log qua Host SSE
kgsh wheels peft bitsandbytes --slug lora --py 312
kgsh batch-run "torchrun --nproc_per_node=4 train.py" --path .\solution -a rtx6000 --comp ten-cuoc-thi --wheels ten_ban/kgsh-wheels-lora
kgsh batch-logs -s batch-1 --tail 80
```
