# Shared video library

> **CN build note.** The CN port ships the directory, the pages and the admin
> workflow, but **no media stack**: there is no `launchpad-videos` CDK stack, no
> publish script and no bundled recordings. Recordings are self-hosted on the
> console host under `/media/` (nginx, outside the git checkout); every media field
> is a permanent HTTPS URL the administrator enters in Video management; the backend
> never uploads, proxies or probes it, and the browser plays it directly. See
> [Media hosting](#media-hosting-cn-build) below.

The console's **Help → Video introductions** entry (`/videos`, `/v2/videos`; Help is a
menu of the top bar, and Video introductions is its only entry) opens a
module library. A V2 module with several recordings has an ordered playlist;
a module with one recording opens its chapter list. Selecting a card opens a
native player that streams from the recording's CDN URL. The feature is gated by the `videos` entry of
`Settings.features` (`GET /api/capabilities`): without it the entry is hidden and
the route renders not-found.

## Directory configuration and publication

The video directory is hub-global ledger data. `GET /api/videos` gives signed-in
members only published snapshots; the library page loads it on entry.
The administrator-only **Manage** tab of the same page (`/v2/videos?view=manage`;
`&edit=new` / `&edit=<id>` open the editor; `/v2/video-management`
redirects here) is backed by `/api/videos/manage`. Members see no tabs; a deep link to
the tab shows the admin-required card. An administrator can add, edit, order, publish, withdraw,
and delete videos. A draft save does not change the public library. Publication
copies the saved draft; later edits stay private until the administrator
publishes again. Every write checks the row's revision, so a stale tab receives
409 and must reload. The backend authorizes all routes, including direct API
calls; the admin UI is an additional navigation gate.

[`backend/app/data/video_sections.json`](../backend/app/data/video_sections.json) fixes the two-level
directory to the V2 navigation: first-level functional areas (Agent development,
Agent runtime, Agent evaluation, Learn, Configuration, and Overview) and their
second-level modules. Admins assign a video to one module; they cannot introduce
a category that drifts from the V2 console. One section has no page of its own:
**Learn → Workshop manuals** (`workshop`, 「实验手册」) holds the student manuals of the
hands-on labs (see [Documents](#documents-workshop-manuals-cn-build)); its `path` is a
deep link into the library filtered to itself (`/v2/videos?category=learn&section=workshop`),
so it never shows a per-module **Demo videos** button. When the navigation moves a module to
another area, edit only this file:
stored drafts and published snapshots keep their old area, and the API places them
under the section's current area on read and on the next publish. A video whose stored
section is `my-connections` is listed under `connections` (remap on read, `_SECTION_ALIASES`
in `services/videos.py`; the stored snapshot is never rewritten). The library groups recordings by
module and recorded console version (`v2` or `classic`), retaining separate
playlists and previous/next navigation within each version. The library
defaults to V2 recordings and offers V2, Classic, and All controls; there is no classic
console, but a recording of one stays
published and viewable under the Classic filter, and the data model has the
`console_version` dimension. The `version`, `category`,
and `section` filters plus title search `q` survive watch/back navigation. All
shows separate cards for both versions of a module, and every card and watch
page identifies its version. A missing `video` opens the library; an invalid
one shows a notice without selecting a substitute. Stable video IDs preserve
old deep links, including a direct link outside the page's default version.

The required new-video fields are recorded console version, first-level area,
second-level module, Chinese title, Chinese introduction, and a permanent HTTPS
CDN URL ending in `.mp4` or `.webm`. Administrators choose the version when
saving a draft. English title/introduction default to Chinese when left blank. A JPEG
poster, WebM fallback, WebVTT captions, duration, chapter metadata, and module
order are optional. Admins can preview the CDN video before publication. The
backend does not upload, proxy, or probe the media; the browser reads it directly
from the CDN. The CDN URL must be uploaded and verified before publishing. The
same absolute URL works in every workspace and environment.

On the first database initialization,
`videos` and `video_catalog_seed` import
[`backend/app/data/videos.initial.json`](../backend/app/data/videos.initial.json)
once. In the CN build that manifest is **empty** (the Global recordings show the
Global console and are not seeded); only the `video_catalog_seed` marker is
written, so restarts never overwrite administrator changes, even after all
videos have been removed. The import path is kept for an operator who wants to
seed a fresh ledger: a manifest entry carries its V2 module as `sectionId`
together with MP4/WebM, poster, captions, chapters and a stable `id`
(`backend/tests/test_videos.py` exercises it against a temporary manifest).

A ledger snapshot without a version is not rewritten. The API derives its version
only when the field is absent: a media path with an immutable
`YYYYMMDD-v2` or `YYYYMMDD-v2-*` revision is V2, while earlier revisions are
classic. New saves and explicit publication store the version in the draft and
published snapshot (a CN ledger only ever holds rows with the field; the rule
is kept for parity with upstream snapshots).

The library mounts no player. The watch view loads only the selected video's
metadata and does not autoplay. Native
controls provide seeking, volume, playback speed (browser dependent), and full
screen. The recording already has visible Chinese subtitles; the optional text
track starts off to avoid duplicate subtitles. WebM supports browsers whose builds
do not include H264/AAC decoding. All content is a recording, not live workspace
state.

The public watch view lists only the selected module. Multiple recordings in
one module expose keyboard-accessible Series/Chapters tabs; a single recording
exposes chapters directly. The directory scrolls independently, and the full
introduction is collapsed until opened. Tab changes keep the player mounted;
selecting another video pauses and unmounts it.

## Documents (workshop manuals, CN build)

A library item is a **recording** (`kind: "video"`, the default — a row without
the field reads as one) or a **document** (`kind: "document"`): a workshop
or student manual published as a PDF and/or a self-contained HTML page. Documents share
the directory, drafts, publication, revision checks and authorization of recordings;
only the media rules differ:

| Field | Recording | Document |
|---|---|---|
| `cdn_url` | permanent HTTPS `.mp4` / `.webm` | `.pdf` or `.html`: a **same-origin `/media/…` path** or a permanent HTTPS URL |
| `alt_url` | must be `null` | optional — the same manual in the **other** format (PDF when `cdn_url` is HTML), `.pdf` / `.html`, same URL forms |
| `poster_url` | optional HTTPS `.jpg` | optional `.jpg` (same-origin path or HTTPS) |
| `webm_url`, `caption_url` | optional | must be `null` |
| `duration_seconds`, `chapters` | optional | must be `0` / `[]` |
| `console_version` | explicit, or derived from the `YYYYMMDD-v2…` revision segment | same rule — `/media/guides/20260101-v2/…` reads as V2 |

A same-origin path (`/media/<section>/<revision>/<file>`) is the natural form for a
document: the browser resolves it against whichever console address the viewer uses
(instance EIP or NLB), and the backend refuses a scheme, host, query, fragment, empty or
dot segment in it (`services/videos.py::_media_path`). A recording's URL stays
absolute (the player's `crossOrigin` fetch needs the exact origin).

**Public shape.** `GET /api/videos` items carry `kind`, `documentUrl` (the file; `""`
for a recording) and `altUrl` (`null` when absent); a document's `sources`, `captions`
and `chapters` are empty. Managed rows (`/api/videos/manage`) carry `kind` and `alt_url`
in `content` / `published_content`.

**Console.** The library shows a document as a card with a 「文档」 badge and an
**「打开手册」** link (plus a secondary **PDF** / **HTML** link for `alt_url`); the
card body opens the ordinary detail route (`?view=watch&video=<id>`), which renders
the title, introduction and the same links and mounts **no `<video>`**. Every link
opens the file in a **new tab** (`target="_blank" rel="noopener noreferrer"`): the
console never embeds documents, because its CSP has `frame-src 'none'`. Documents are
left out of the per-module **Demo videos** drawer. In **Manage**, the editor's
**Content type** selector switches the form to the document fields (manual URL,
other-format URL); the recording-only fields are hidden and sent as empty.

**Hosting.** Stage the files under a new revision directory of the media root, ASCII
file names preferred:

```
/home/ubuntu/launchpad-media/guides/20260101-v2/user-guide.pdf
/home/ubuntu/launchpad-media/guides/20260101-v2/user-guide.html
```

nginx serves them as `/media/guides/20260101-v2/…` with `application/pdf` /
`text/html; charset=utf-8` (the `/media/` block's explicit MIME map + `charset utf-8` —
`octet-stream` would make the browser download them). The directory name under `/media/` is free-form; only the
`YYYYMMDD-v2-…` revision segment matters (the V2 classifier reads it). The `/media/` responses carry the console's security headers:
an HTML manual must be **self-contained with no inline `<script>`** (`script-src 'self'`
blocks inline scripts; inline `<style>` and `data:` images are allowed). Before
publishing, open both URLs in a browser on the deployed console and confirm the PDF renders
inline and the HTML page shows its images.

**Publish a manual (API).** As an administrator (session cookie), create the draft:

```http
POST /api/videos/manage
Content-Type: application/json

{
  "kind": "document",
  "category_id": "learn",
  "section_id": "workshop",
  "console_version": "v2",
  "title": {"zh-CN": "用户手册", "en": "User guide"},
  "description": {"zh-CN": "用户手册，含 HTML 与 PDF 两种格式。",
                  "en": "User guide, HTML and PDF."},
  "cdn_url": "/media/guides/20260101-v2/user-guide.html",
  "alt_url": "/media/guides/20260101-v2/user-guide.pdf",
  "sort_order": 10
}
```

`201` returns the managed row with its `id` and `revision` (1). Then publish it:
(An administrator-only companion such as `admin-checklist.pdf` is a second,
PDF-only item: `"cdn_url": "/media/guides/20260101-v2/admin-checklist.pdf"`,
no `alt_url`.)

```http
POST /api/videos/manage/<id>/publish
Content-Type: application/json

{"expected_revision": 1}
```

A replacement manual goes under a **new revision directory** (the files are cached
immutably for a year) and a `PUT /api/videos/manage/<id>` with the new paths and the
row's current `expected_revision`, followed by another publish.

## Demo videos inside each module

Every V2 module page shows its own recordings without leaving the page. Each
published collection carries its module's V2 sidebar `path` from
`video_sections.json`. The V2 shell loads the published catalog once, resolves
the current location to its sidebar entry (sub-pages, `?view=` views, and the
agent flows listed under an entry's `also` count as that module), and gives
the page header a **Demo videos** button when the module has V2 recordings.
The button shows the recording count when there is more than one. Classic-only
recordings, the library page itself, and a failed catalog load show no button.
The button opens a drawer with the shared player, the module's playlist, and
chapters. **Open in the video library** jumps to the same video's watch page.
Closing the drawer or navigating away unmounts and pauses the player. A video
reaches its module's button once it is published under that module. The shell
reloads the catalog when the administrator leaves video management; other open
tabs pick changes up on their next page load.

## Media hosting (CN build)

The CN build deploys **no media infrastructure**: there is no media stack and no
publish or catalog-validation script. **Recordings are self-hosted on the console host**: nginx serves the directory `/home/ubuntu/launchpad-media/`
as `/media/` on the console port, next to the SPA and the API — static files only,
no directory listing, byte-range requests, explicit MIME types for `.mp4`, `.webm`,
`.vtt` and `.jpg`, and `Cache-Control: public, max-age=31536000, immutable`
(`infra/ec2/nginx-site.sh`). The directory lives outside the git checkout; a fresh
host creates it at first boot and `scripts/host-update.sh` never writes to it.
Staging a file on the host is an operator's step
([deploy.md §8.8](cn/interfaces/deploy.md#88-self-hosted-demo-video-media)).

**Path convention** (one immutable revision directory per recording):

```
/media/<section>/<YYYYMMDD-v2>/<slug>.zh-CN.mp4     primary source
/media/<section>/<YYYYMMDD-v2>/<slug>.zh-CN.webm    optional second source
/media/<section>/<YYYYMMDD-v2>/<slug>.jpg           poster
/media/<section>/<YYYYMMDD-v2>/<slug>.zh-CN.vtt     captions (WebVTT)
```

`<section>` is the V2 section id from `video_sections.json` (for example `agents`,
`chat`), the revision segment is the recording date and the console version,
optionally followed by a tag of your own, and `<slug>` is a short ASCII name. A path whose revision
segment matches `YYYYMMDD-v2…` is classified as a V2 recording when the entry
carries no explicit console version. Publish a replacement under a **new revision
directory** instead of overwriting — the year-long immutable cache means an
overwritten file would keep playing the old bytes in every browser that saw it.
Media binaries never enter Git.

**Which origin to write.** The media URL entered in Video management is the full
`https://<host>:<port>/media/…` address — the same host and port the viewer's
browser shows for the console (the `ConsoleUrl` output, or the NLB address when the
console is reached through one). The player requests media with
`crossOrigin="anonymous"`, so a URL on a *different* host than the page (the
instance IP while viewers use the NLB IP, or the reverse) is a cross-origin request
that nginx — which sends no CORS headers for `/media/` — would make the browser
refuse. Any other permanent, credential-free HTTPS URL (an operator-run CDN) is
accepted by the backend; such a host must then allow anonymous cross-origin
`GET`/`HEAD` with `Range` itself. The backend stores and serves URLs only; it never
uploads, proxies or probes media. Publish only material intended for tutorial
viewers.

## Publish or update a video

1. Stage the finished `.mp4` (and optional `.webm`, JPEG poster, WebVTT captions)
   on the console host under a new revision directory of
   `/home/ubuntu/launchpad-media/<section>/<YYYYMMDD-v2>/` — the steps are in
   [deploy.md §8.8](cn/interfaces/deploy.md#88-self-hosted-demo-video-media)
   (upload to the environment's artifacts bucket from the producer machine, copy
   onto the host with the instance role). Check `https://<console>/media/…` for the video and
   caption files with a `Range` request and in a browser. Staging a file does not
   publish a Launchpad directory entry.
2. As an administrator, open **Help → Video introductions** in V2 and switch to the **Manage**
   tab (`/v2/videos?view=manage`). Add a
   video with its first- and second-level V2 categories, recorded console version,
   title, introduction, and the media URL (`https://<console>/media/…mp4`). Set
   optional media, duration, chapters, and order as needed. Save the draft, preview
   the link in the editor, then select **Publish**.
3. Open `/v2/videos` or `/videos` as a member. Check its module card, episode
   selection, playback, chapter seeking and, for a V2 recording, the **Demo
   videos** button on the module's own page. Edits to a published video remain
   private until republished; **Withdraw** hides it without deleting its draft.
   Deleting a directory row does not delete CDN media.

Publishing directory metadata needs no Git commit, frontend redeployment or
backend restart.
