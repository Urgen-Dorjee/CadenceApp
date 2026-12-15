/**
 * Downloads FFmpeg and FFprobe for this platform to resources/ffmpeg/.
 * Run: node scripts/download-ffmpeg.cjs
 *
 * Pinned to FFmpeg 9.0.2 on every platform, never "latest": 9.1's AAC encoder stalls
 * for good where silence turns to sound (its new default coder) or fails an assertion
 * in aacenc.c (the old one), so saving as M4A broke. Move to a newer version only once
 * `npm run test:backend` and an M4A save of a real jukebox pass with it.
 */
const { installTool } = require('./tool-download.cjs');

const VERSION = '9.0.2';
const MAC = 'https://ffmpeg.martin-riedl.de/download/macos';
const MAC_ARM = `${MAC}/arm64/1789931890_${VERSION}`;
const MAC_INTEL = `${MAC}/amd64/1789931006_${VERSION}`;
const LINUX = 'https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/autobuild-2026-10-31-12-59/ffmpeg-n9.0.2-39-g7adfbe40dc';

installTool({
  title: `FFmpeg ${VERSION}`,
  folder: 'ffmpeg',
  binaries: ['ffmpeg', 'ffprobe'],
  sources: {
    'win32-x64': [`https://github.com/GyanD/codexffmpeg/releases/download/${VERSION}/ffmpeg-${VERSION}-essentials_build.zip`],
    'darwin-arm64': [`${MAC_ARM}/ffmpeg.zip`, `${MAC_ARM}/ffprobe.zip`],
    'darwin-x64': [`${MAC_INTEL}/ffmpeg.zip`, `${MAC_INTEL}/ffprobe.zip`],
    'linux-x64': [`${LINUX}-linux64-gpl-9.0.tar.xz`],
    'linux-arm64': [`${LINUX}-linuxarm64-gpl-9.0.tar.xz`],
  },
}).catch((err) => {
  console.error(err.message);
  process.exit(1);
});
