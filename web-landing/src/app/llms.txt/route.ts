import { SITE_DESCRIPTION, SITE_NAME, SITE_URL } from "@/lib/seo";

export const dynamic = "force-static";

export function GET(): Response {
  if (process.env.BURSAWATCH_PREVIEW_MODE === "1") {
    return new Response(null, { status: 404 });
  }

  const body = [
    `# ${SITE_NAME}`,
    "",
    `> ${SITE_DESCRIPTION}`,
    "",
    "## Halaman dan contoh",
    "",
    `- [Bursawatch](${SITE_URL}): Gambaran produk dan status demo Discord.`,
    `- [Berita emiten BEI](${SITE_URL}#isinya): Kategori berita dan contoh update di Discord.`,
    `- [Swing board](${SITE_URL}#swing-board): Contoh trading plan dengan entry, stop-loss, dan target.`,
    `- [Bursawatch Pagi](${SITE_URL}#bursawatch-pagi): Pratinjau outlook IHSG dan agenda ekonomi.`,
    `- [Pengaturan Bursawatch](${SITE_URL}#atur): Contoh pengaturan sumber, channel, dan jadwal.`,
    "",
  ].join("\n");

  return new Response(body, { headers: { "Content-Type": "text/plain; charset=utf-8" } });
}
