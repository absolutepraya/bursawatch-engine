import { SITE_ORIGIN } from "./robots";

export const SITE_NAME = "Bursawatch";
export const SITE_URL = `${SITE_ORIGIN}/`;
export const SITE_TITLE = "Bursawatch | Berita Saham Indonesia di Discord";
export const SITE_DESCRIPTION =
  "Bursawatch mengirim rangkuman berita saham Indonesia dan trading plan sekuritas ke Discord. Ringkasan AI menyertakan tautan ke sumber aslinya.";
export const SOCIAL_IMAGE = {
  url: "/landing/bursawatch-share.png",
  width: 1200,
  height: 630,
  alt: "Bursawatch: berita saham Indonesia langsung di Discord",
};

export const SITE_SCHEMA = {
  "@context": "https://schema.org",
  "@graph": [
    {
      "@type": "WebSite",
      "@id": `${SITE_URL}#website`,
      url: SITE_URL,
      name: SITE_NAME,
      inLanguage: "id",
      mainEntity: { "@id": `${SITE_URL}#software` },
    },
    {
      "@type": "SoftwareApplication",
      "@id": `${SITE_URL}#software`,
      url: SITE_URL,
      name: SITE_NAME,
      description: SITE_DESCRIPTION,
      inLanguage: "id",
      mainEntityOfPage: SITE_URL,
    },
  ],
};
