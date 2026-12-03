import type { MetadataRoute } from "next";
import { SITE_URL } from "@/lib/seo";

export const dynamic = "force-static";

export default function sitemap(): MetadataRoute.Sitemap {
  return process.env.BURSAWATCH_PREVIEW_MODE === "1" ? [] : [{ url: SITE_URL }];
}
