/**
 * Example Cloudflare Email Worker for forwarding inbound travel emails to tripv.
 *
 * Bindings to configure in Cloudflare Workers:
 *   - TRIPV_INBOUND_URL   (e.g. "https://trips.yourdomain.com/api/v1/inbound/email")
 *   - INBOUND_EMAIL_SECRET (secret matching server .env INBOUND_EMAIL_SECRET)
 *   - BACKUP_FORWARD_TO   (optional: your personal email for an archive copy)
 *
 * Route catch-all or sub-addressed mail (e.g. trips+*@yourdomain.com) in
 * Cloudflare Email Routing -> Routing Rules -> Send to Worker.
 */
export default {
  async email(message, env, ctx) {
    const rawEmail = await new Response(message.raw).arrayBuffer();

    const resp = await fetch(env.TRIPV_INBOUND_URL, {
      method: "POST",
      headers: {
        "Content-Type": "message/rfc822",
        "X-Inbound-Secret": env.INBOUND_EMAIL_SECRET,
        "X-Envelope-To": message.to,
        "X-Envelope-From": message.from,
      },
      body: rawEmail,
    });

    if (!resp.ok) {
      const detail = await resp.text().catch(() => "");
      console.error(`tripv webhook failed (${resp.status}): ${detail.slice(0, 200)}`);
      // Optionally keep a fallback copy or reject so SMTP retries on transient 5xx:
      if (resp.status >= 500) {
        message.setReject(`Temporary processing error (${resp.status})`);
        return;
      }
    }

    if (env.BACKUP_FORWARD_TO) {
      await message.forward(env.BACKUP_FORWARD_TO);
    }
  },
};
