# Syllva

[한국어](README.ko.md) · **[Official Documentation](https://just-simple0.github.io/Syllva/)**

[![CI](https://github.com/Just-Simple0/Syllva/actions/workflows/ci.yml/badge.svg)](https://github.com/Just-Simple0/Syllva/actions/workflows/ci.yml)
![Version](https://img.shields.io/badge/version-0.1.3--beta-orange)
![Python](https://img.shields.io/badge/python-%3E%3D3.11-blue)
![License](https://img.shields.io/badge/license-MIT-green)

> A local-first desktop study library for course files and text transcripts.

- Check Canvas assignments, announcements and modules when the app reconnects.
- Keep supported Canvas attachment bytes locally; content inside LearningX is separate.
- Track submission status **in Syllva only**. It does not submit to Canvas or write back to Canvas status.
- Import existing text transcripts and match them to confirmed recording dates. Source builds can optionally transcribe an existing local MP3, WAV or AAC M4A and preview the result before importing. No recording or live captions.

In the **fixed Korean speech build for Apple Silicon**, choose **음성 모델 다운로드** on first use to download BuzzASR Korean (1.65 GB). You can choose **나중에 받기** and use the rest of Syllva immediately. **전사 → 한국어 음성 모델 관리…** shows status, lets you retry, and removes only the verified app-managed model after confirmation. Recordings stay local; no model picker, automatic download, or engine fallback. The ordinary Core has no speech runtime; the older CTranslate2 developer build retains its native folder picker. See the [build and release gates](docs/plans/fixed-korean-transcription.md).

Choose a single mono/stereo MP3 or AAC M4A audio track, or a mono 16-bit PCM WAV at 16 kHz. **Both limits apply: 200 MiB and 120 minutes of decoded audio.** Only an explicitly imported transcript enters intake review; audio is not kept in the library. A short synthetic GPU preview in an isolated unsigned app does not establish real lecture accuracy or a signed installer release.

> [!WARNING]
> **Source-based beta.** This example uses the local library without a token. Canvas setup is in the desktop app; a live school account and native desktop validation are separate.

## Local quick start

Requires Python 3.11+ and a checkout. Close the desktop Core before the CLI opens the same library.

```bash
git clone https://github.com/Just-Simple0/Syllva.git
cd Syllva
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e '.[pdf,web,keyring]'

syllva core --self-check
syllva course add NET "Computer Networks" --semester 2026-2
syllva intake add lecture.pdf --course NET
syllva intake run
syllva intake list
```

Use a local course file you are allowed to keep in place of `lecture.pdf`. The v1.2 `syllva setup`, standalone KNU sync scripts and Notion/Drive settings interface are retired from the current runtime. Existing files and configuration are not removed.

## Documentation

The primary reader experience is the **[Syllva Docs site](https://just-simple0.github.io/Syllva/)**, which provides searchable English/Korean navigation for:

- User Guide
- Operator Guide
- Concepts
- Reference

The Markdown sources remain version-controlled under [`docs/`](docs/README.md). Historical implementation plans and UX review records remain in [`docs/plans/`](docs/plans/) and [`docs/ux/`](docs/ux/) as engineering evidence rather than beginner documentation.

## Development

```bash
python -m pytest -q
python scripts/lint_behavior_projection.py
python -m compileall -q src
```

The documentation site lives in [`docs-site/`](docs-site/README.md) and is built with Astro Starlight from the repository Markdown sources.

## License

Syllva is licensed under the [MIT License](LICENSE).
