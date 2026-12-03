import "@fontsource-variable/hanken-grotesk";
import "./globals.css";
import type { Metadata, Viewport } from "next";
import { SITE_DESCRIPTION, SITE_NAME, SITE_TITLE, SITE_URL, SOCIAL_IMAGE } from "@/lib/seo";

export const metadata: Metadata = {
  title: SITE_TITLE,
  description: SITE_DESCRIPTION,
  ...(process.env.BURSAWATCH_PREVIEW_MODE === "1"
    ? { robots: { index: false, follow: false } }
    : {
        metadataBase: new URL(SITE_URL),
        alternates: { canonical: SITE_URL },
        openGraph: {
          type: "website",
          url: SITE_URL,
          siteName: SITE_NAME,
          locale: "id_ID",
          title: SITE_TITLE,
          description: SITE_DESCRIPTION,
          images: [SOCIAL_IMAGE],
        },
        twitter: {
          card: "summary_large_image",
          title: SITE_TITLE,
          description: SITE_DESCRIPTION,
          images: [{ url: SOCIAL_IMAGE.url, alt: SOCIAL_IMAGE.alt }],
        },
      }),
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  colorScheme: "dark",
  themeColor: "#141615",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="id" data-scroll-behavior="smooth">
      <body>{children}</body>
    </html>
  );
}
