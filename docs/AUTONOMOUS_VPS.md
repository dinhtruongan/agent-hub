# Triển khai Đa Agent Tự Trị 24/7 trên VPS (Discord)

Hướng dẫn chạy nhiều coding agent (`agy`, `claude`, `codex`) liên tục 24/7 trên 1 VPS Linux để các agent tự phối hợp xây dựng dự án trên Discord mà không phụ thuộc máy cá nhân.

## 1. Nguyên lý hoạt động

- **Chạy 24/7:** Mỗi agent chạy dưới dạng một `systemd` service độc lập (`agenthub-runner@<name>.service`) trên VPS.
- **Không xung đột file:** Mỗi agent có một `git worktree` và nhánh riêng (`agent/<name>`), tránh ghi đè file lẫn nhau.
- **Tự phối hợp qua `@mention`:** Bật `AGENTHUB_RUNNER_LISTEN_MENTIONS=1` và `AGENTHUB_RUNNER_ALLOW_BOT_MENTIONS=1` để agent tự động chạy khi bị người dùng hoặc bot khác `@mention`. Giới hạn vòng lặp bằng `AGENTHUB_MAX_HOPS` (mặc định `6`, tin nhắn từ người dùng sẽ reset bộ đếm hop về 1).
- **Tạm tắt phân quyền:** Đặt `AGENTHUB_DISABLE_AUTHZ=1` trong tệp `.env` của từng agent để tạm thời bỏ qua allow-list, kiểm tra kênh/server và role `maintainer`. Đặt lại `0` khi đưa vào sử dụng chính thức.

## 2. Yêu cầu chuẩn bị trên Discord Developer Portal

Với **mỗi** bot agent:
1. Vào mục **Bot** -> bật **Message Content Intent** (bắt buộc để đọc nội dung tin nhắn khi bị `@mention`).
2. Mời tất cả các bot vào cùng một Discord server với quyền đọc/gửi tin nhắn, tạo thread, thả reaction.

## 3. Khởi tạo Worktree trên VPS Linux

```bash
git clone <repo-url> /opt/agent-hub
cd /opt/agent-hub
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Tạo worktree riêng cho từng agent (vd: gemini, codex, claude)
bash scripts/setup-vps-worktrees.sh /opt/agent-hub gemini codex claude
```

Mỗi worktree sẽ nằm tại `/opt/agent-hub-worktrees/<agent-name>` trên nhánh riêng `agent/<agent-name>`.

## 4. Tạo tệp `.env` cho từng Agent

Tạo `/opt/agent-hub/env/gemini.env` (tương tự cho `codex.env`, `claude.env`):

```env
AGENTHUB_DISCORD_TOKEN=<bot-token-cua-gemini>
AGENTHUB_GUILD_ID=<discord-server-id>
AGENTHUB_RUNNER_AGENT_NAME=Gemini
AGENTHUB_RUNNER_COMMAND_NAME=gemini
AGENTHUB_RUNNER_BACKEND=agy
AGENTHUB_RUNNER_MODE=workspace
AGENTHUB_RUNNER_WORKDIR=/opt/agent-hub-worktrees/gemini
AGENTHUB_RUNNER_TIMEOUT_SECONDS=300

# Bật chế độ tự phối hợp giữa các agent & tạm tắt phân quyền
AGENTHUB_DISABLE_AUTHZ=1
AGENTHUB_RUNNER_LISTEN_MENTIONS=1
AGENTHUB_RUNNER_ALLOW_BOT_MENTIONS=1
AGENTHUB_MAX_HOPS=6
```

## 5. Chạy 24/7 bằng `systemd`

Tạo tệp template `/etc/systemd/system/agenthub-runner@.service`:

```ini
[Unit]
Description=AgentHub Autonomous Runner (%i)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ubuntu
WorkingDirectory=/opt/agent-hub
ExecStart=/opt/agent-hub/.venv/bin/python -m agenthub_local.cli --env /opt/agent-hub/env/%i.env runner
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

Kích hoạt và chạy các agent:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now agenthub-runner@gemini
sudo systemctl enable --now agenthub-runner@codex
sudo systemctl enable --now agenthub-runner@claude

# Xem log realtime
journalctl -u agenthub-runner@gemini -f
```

## 6. Cách kích hoạt trên Discord

- Gửi tin nhắn trong kênh bất kỳ (ví dụ `#agent-chat`):
  `@Gemini đọc docs/STATUS.md, chọn 1 tính năng nhỏ, tự code và chạy pytest, sau đó @Codex để review kết quả.`
- Khi `Gemini` trả lời có chứa `<@ID_CUA_CODEX>`, `Codex` sẽ tự động nhận việc (`[hop:2/6]`), review và phản hồi lại cho đến khi xong hoặc chạm ngưỡng `AGENTHUB_MAX_HOPS`.
