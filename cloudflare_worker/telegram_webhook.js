/**
 * cloudflare_worker/telegram_webhook.js (Tùy chọn - miễn phí 100,000 req/ngày)
 *
 * Dùng khi bạn muốn bấm nút trên Telegram -> kích hoạt GitHub Actions NGAY LẬP TỨC (~5 giây)
 * thay vì chờ cron mỗi 5 phút.
 *
 * Biến môi trường (Cloudflare Worker Secrets):
 *   - GITHUB_PAT      : GitHub Personal Access Token (quyền repo / actions:write)
 *   - GITHUB_OWNER    : jonson42
 *   - GITHUB_REPO     : VideoAuto
 *   - TELEGRAM_SECRET : Chuỗi bí mật bất kỳ để xác thực header X-Telegram-Bot-Api-Secret-Token
 *
 * Đăng ký Webhook sau khi deploy Worker:
 *   https://api.telegram.org/bot<TELEGRAM_BOT_TOKEN>/setWebhook?url=https://<worker-url>&secret_token=<TELEGRAM_SECRET>
 *
 * Lưu ý: Nếu dùng Webhook (Worker) thì chế độ polling getUpdates (--once / cron) sẽ không nhận update nữa.
 */

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("OK", { status: 200 });
    }

    if (env.TELEGRAM_SECRET) {
      const token = request.headers.get("X-Telegram-Bot-Api-Secret-Token");
      if (token !== env.TELEGRAM_SECRET) {
        return new Response("Unauthorized", { status: 401 });
      }
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("Bad Request", { status: 400 });
    }

    // Chỉ chuyển tiếp sự kiện bấm nút (callback_query) hoặc tin nhắn văn bản (nhập giờ / /status)
    if (!update.callback_query && !update.message) {
      return new Response("Ignored", { status: 200 });
    }

    const owner = env.GITHUB_OWNER || "jonson42";
    const repo = env.GITHUB_REPO || "VideoAuto";
    const ghUrl = `https://api.github.com/repos/${owner}/${repo}/dispatches`;

    const resp = await fetch(ghUrl, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${env.GITHUB_PAT}`,
        Accept: "application/vnd.github+json",
        "User-Agent": "VideoAuto-Telegram-Relay",
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        event_type: "telegram-fb-action",
        client_payload: { update },
      }),
    });

    if (!resp.ok) {
      const errText = await resp.text();
      return new Response(`GitHub dispatch failed: ${errText}`, { status: 500 });
    }

    return new Response("Dispatched", { status: 200 });
  },
};
