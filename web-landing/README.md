# Bursawatch landing

Independent Next.js landing page in casual Indonesian. Its Discord frames are
static recreations of real Bursawatch deliveries, built from
`src/lib/landing-content.ts` and the images in `public/landing/`; the page does
not request prices, run jobs or deliver messages. The Discord demo buttons
are muted, disabled and labelled "Demo coming soon". Workspace demo buttons
are omitted for now.
The header, config section and footer link to the authenticated workspace
(`/workspace`) on `BURSAWATCH_CONFIG_URL`.
The workspace and all configuration live in [`../web-config/`](../web-config/README.md)
in this repository. The backend packages remain separate deployment units;
this app does not require their services to run locally.

## Local development

Use Node 24. Start `web-config` on port 3100, then run:

```bash
cd web-landing
npm ci
npm run dev
```

Open `http://localhost:3200`. Workspace links default to
`http://localhost:3100` in development. Set `BURSAWATCH_CONFIG_URL` in the
server environment or an untracked `.env.local` for another origin. It must
be an origin only: no credentials, path, query or fragment. HTTP is accepted
only for local development loopback addresses.

## Validation and deployment boundary

```bash
BURSAWATCH_CONFIG_URL=https://config.example.test npm run check
```

That example is a validation placeholder, not a deployment destination.
Production builds fail unless `BURSAWATCH_CONFIG_URL` names an HTTPS workspace
origin (not localhost). Set the real origin before building: the static landing
embeds its navigation URLs at build time. Rebuild to change destinations.
`npm start` serves the Node production build on port 3200. The Cloudflare
Worker target is `bursawatch-landing`, configured in `wrangler.jsonc`.
`npm run check:workers` builds and dry-runs the Workers package;
`npm run preview:workers` serves that package locally. Development output is
`.next-dev`, separate from Node production `.next-build` and OpenNext `.next`
plus `.open-next`. Images use their original assets without a hosted optimizer.
See [DEPLOYMENT.md](../DEPLOYMENT.md) for environment and release checks.

## Source and brand provenance

For browser checks, install Chromium with `npx playwright install chromium`,
start the local server, then run `npm run test:browser`. When checking a
production build, pass the same `BURSAWATCH_CONFIG_URL` used at build time.
The smoke test checks the skip link, disabled demo buttons, workspace URLs, the labelled
Discord recreations, image loading, three viewport sizes, 200% text and 44px
targets. It never follows links to an external deployment.

Migrated as a fresh source snapshot on 2026-09-18 from the team's prior web
implementation at commit `501c0f896f94b8258325fa7e6e6e0b510ed30692`. Original
history was not imported or rewritten. This extraction is not a claim that
the original work was created on the migration date. The destination is the
user's standalone web repository; the web packages were then imported into
`absolutepraya/bursawatch-engine` on 23 September 2026.
See the [migration record](../web-config/docs/MIGRATION.md) for the source
snapshot, public catalog review and backend boundary.

`src/components/brand.tsx`, `src/app/icon.svg`, `src/app/apple-icon.png` and
the landing styles retain the approved Signal Fold identity. They are
intentionally mirrored with the sibling application. Coordinate future brand
changes across both packages. `public/landing/` holds source logos, charts and
screenshots copied from the launch film's `assets/` (now in
`~/Documents/Hackathon Dumps/bursawatch/2026-sectors-hackathon/video/`), approved for public use on
2026-10-05. The landing imports no private watcher configuration. See [DESIGN.md](DESIGN.md) and [AGENTS.md](AGENTS.md)
for the active visual and engineering contracts.
