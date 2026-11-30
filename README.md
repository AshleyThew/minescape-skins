# minescape-skins

Source images for every NPC and player skin on [MineScape](https://minescape.me), and the pipeline that turns them into something the server can load at runtime.

Each skin is one PNG under [`skins/`](skins), filed by OSRS region and named after the key the server looks it up by. A pull request is only checked; **merging** is what uploads the changed images to [MineSkin](https://mineskin.org) and publishes a new manifest as a GitHub release. The server plugin pulls that release on startup, verifies its SHA-256, and swaps the skins in — no plugin rebuild, no redeploy.

## Adding or changing a skin

`main` takes pull requests only, so every change goes through one.

1. Branch, and drop a **64×64 PNG** into the region folder the NPC belongs to, named in `UPPER_SNAKE_CASE` — the filename *is* the name the server and the dialogue editor use (`skins/kandarin/MAGE_OF_ZAMORAK.png` → `MAGE_OF_ZAMORAK`).
2. Open a PR. CI validates names, regions, duplicates and image format, and comments on anything wrong. **Nothing is uploaded** — a PR you revise ten times, or close unmerged, costs no MineSkin quota. It also prints what merging *would* upload.
3. Merge. CI uploads the changed images, rebuilds the manifest and publishes it as a release. MineSkin allows 100 uploads an hour, so a batch larger than that publishes what it can and finishes with a warning saying when the quota resets; run **Release skins** again from the Actions tab after that to carry on. No run sleeps waiting for the quota, and there is no scheduled job.
4. The change reaches every region on the next server start, or immediately with `/skins pull`.

To replace an existing skin, overwrite its PNG — keep the filename and the server keeps the reference. Moving a skin to a different region folder is free: it renames nothing and costs no upload.

## Skins Mojang has already signed

If you built the skins by wearing them on a Minecraft account, Mojang signed each one the moment you put it on. That signed texture is exactly what an upload would produce, so there is no reason to spend MineSkin quota getting another — drop it in [`pending/`](pending) and merging copies it straight into the manifest:

```bash
python tools/pending.py --add BANDIT --profile YourAccountName   # reads it from Mojang
python tools/pending.py --check                                  # verifies the folder
```

Nothing is taken on trust. Both on the pull request and again on merge, every entry is checked against Mojang itself: the signature has to verify against [Mojang's published profile-property keys](https://api.minecraftservices.com/publickeys), the signed payload has to point at `textures.minecraft.net`, its model has to match the `.slim` marker on the filename, and the image Mojang serves has to be — pixel for pixel — the PNG in the pull request. An entry that fails any of those is reported on the PR and simply left out; that skin is then uploaded the ordinary way, so a bad entry can slow a release down but cannot put a wrong texture in the manifest.

This is how a batch of several hundred skins lands in one merge instead of crawling through quota windows for hours. [`pending/README.md`](pending/README.md) has the file format.

## Region folders

Folders are OSRS world regions, not cities:

`asgarnia` · `feldip_hills` · `fremennik_province` · `great_kourend` · `kandarin` · `karamja` · `kebos_lowlands` · `kharidian_desert` · `misthalin` · `morytania` · `tirannwn` · `troll_country` · `varlamore` · `wilderness`

plus two that are not places:

- **`multi`** — used across more than one region: generic NPCs (guards, bartenders, `MAN`, `WOMAN`), the default player skins, monsters that spawn all over.
- **`other`** — Tutorial Island, Zanaris, the Abyss, instanced and minigame-only areas, and anything that could not be placed confidently.

**The folder is organisation only.** The server resolves a skin by name and never sees the region, which is why **a name must be unique across every folder** — two files called `BOB.png` in different regions is an error, and CI fails the PR and comments which files clashed.

Skins were placed by [`tools/classify.py`](tools/classify.py): first from the MineScape dialogue tree, which is filed by city and says where this server actually uses each skin, and otherwise from [`tools/region_overrides.json`](tools/region_overrides.json), researched from the OSRS Wiki. Correct a placement by moving the file (and the override entry, if it has one).

## Slim (Alex) skins

End the filename `.slim.png` for a 3px-arm Alex model instead of Steve:

```
skins/misthalin/BOB.slim.png   ->  skin name BOB, Alex model
skins/misthalin/BOB.png        ->  skin name BOB, Steve model
```

The `.slim` is a marker, not part of the name — so those two are a **duplicate name clash**, not two different skins.

The model is baked into the signed texture Mojang returns, so switching a skin between Steve and Alex re-uploads it even when the image bytes are identical.

### Why PNG and not JPG

Minecraft skins need an alpha channel for the hat and jacket overlay layers, and JPEG is lossy, so it shifts the exact pixel colours the model relies on. A JPEG skin renders with opaque black boxes over the overlays. `tools/validate.py` rejects anything that is not a PNG.

Both 64×64 and the pre-1.8 64×32 layout are accepted — four skins (`DIANGO`, `DUKE_HORATIO`, `SRAM`, `WEREWOLF`) are genuinely 64×32. New skins should be 64×64.

## `manifest.json`

**Not stored in git.** `main` takes pull requests only, and a personal repository cannot grant GitHub Actions a bypass to commit there, so the published release *is* the store: each run reads the previous release's `manifest.json` as its baseline and publishes a new one. That is also what lets an unchanged skin keep its original texture and signature forever.

```json
{
  "version": 1,
  "generated": "2026-09-09T04:12:33Z",
  "commit": "…",
  "count": 499,
  "skins": {
    "ADAM": {
      "texture":      "ewogICJ0aW1lc3RhbXAi…",
      "signature":    "gGlNQhdpzoXm3Iyt…",
      "image_sha256": "…",
      "texture_url":  "https://textures.minecraft.net/texture/…",
      "region":       "misthalin",
      "slim":         true,
      "display":      "The Noob"
    }
  }
}
```

`texture` and `signature` are the Mojang texture property and its signature — what the server puts on a `GameProfile`. `display` is an optional label; without it the server derives one from the name. `region` and `slim` mirror the file's folder and its `.slim.png` suffix, and are re-derived on every run, so moving or renaming a file updates the manifest without costing an upload. `slim` is omitted for Steve-model skins.

`image_sha256` is the digest of the PNG in this repo, and it is what makes incremental uploads work: CI re-uploads a skin only when its image digest changes. **Unchanged entries are copied through byte-for-byte, so working signatures are never regenerated.** A changed skin that comes with a verified entry in [`pending/`](pending) takes its texture from there instead of from an upload.

Posed skins (below) are entries too, named `BASE@POSE`, with a `posed` object; see [Posed skins](#posed-skins).

## Posed skins

The resource pack draws a player-model NPC seated, kneeling and so on when its skin carries a pose marker. Each pose a skin is needed in is its own signed texture, so its own manifest entry — but nobody draws those images: they are stamped from the base skin when merging, from a list.

### The list: `posed.json`

```json
{
  "skins": {
    "DEFAULT_MALE_WHITE": ["seated", "kneeling"],
    "MAN": ["seated"]
  }
}
```

Each key is a skin name, as its file is named; each value the poses it is needed in, by the names the resource pack gives them. **Only listed pairs are produced** — that list above is three uploads, not every skin times every pose. One file for the whole repo rather than one per region: names are global, a skin can move between region folders for free without its poses moving with it, and duplicates are caught in one place.

### What gets uploaded

For each pair, merging stamps the base PNG and uploads it as the entry `BASE@POSE` (`MAN@SEATED`; pose upper-cased), with the base's model (Steve, or Alex for a `.slim.png`) and the base's region. The marker is two pixels in the skin's top-left corner, which no part of the model uses; every other pixel is the base unchanged:

| Pixel | R | G | B | A |
|---|---|---|---|---|
| (0,0) | 80 | 79 | 83 | 255 |
| (1,0) | marker version, 2 | kind: 0 wide (Steve), 1 slim (Alex) | the pose's id, 0–63 | 255 |

`python tools/posed.py --stamp IN.png OUT.png --id 0 --kind slim` stamps one by hand (or `--pose seated`, which looks the id up). Stamping refuses a base that is not 64×64 or already carries the marker (pixel (0,0) reading 80, 79, 83 at alpha 254 or more), and checks afterwards that only those two pixels changed. Whatever art a base had in those two pixels is overwritten — twelve current skins have something there (the six `DEFAULT_*` bodies, the jack-lantern and skeleton costumes, `MAN`, `GARDNER_GHOST`), none of it visible in game.

```json
"MAN@SEATED": {
  "texture": "…", "signature": "…", "image_sha256": "…", "texture_url": "…",
  "region": "multi",
  "posed": {"base": "MAN", "pose": "seated", "id": 0, "kind": 0, "marker": 2, "base_sha256": "…"}
}
```

A posed entry is re-uploaded only when what it was stamped from changes — `base_sha256` (the base PNG's digest), the pose's `id`, the `kind` or the `marker` version — so:

- an unchanged pair is never uploaded again;
- changing a base PNG re-uploads it and every listed pose of it;
- adding a pose to the list uploads that pair only;
- removing a pair from the list (or deleting its base) drops its entry;
- moving the base to another region folder costs nothing, and switching it to `.slim` re-uploads its poses with the Alex model.

Posed uploads go through the same MineSkin client, quota and retries as everything else, after the plain skins, and count towards the 50-replacement cap (lifted the same way, with `allow_replacements`). A run the quota cuts short leaves the remaining pairs for the next run of *Release skins*, like any other skin. The `pending/` route does not cover them: their image is not a file in this repository.

### Pose names and ids come from the resource pack

The pack publishes `poses.json` in its release, and owns the names and ids. CI reads it from `https://github.com/Dablakbandit/minescape-resourcepack/releases/download/patreon/poses.json` (public, no token; checked against the `poses.json.sha1` beside it). `--poses <path or URL>`, or `POSES_JSON` in the environment, points at another — a local copy for testing, for instance [`tests/fixtures/poses.json`](tests/fixtures/poses.json).

- **On a pull request** `tools/posed.py --check` fails on a listed skin that does not exist or is not 64×64, a pose the pack does not have, a skin listed twice or a pose listed twice, a name containing `@`, or a base that already carries a marker. If the pack's `poses.json` cannot be fetched it warns instead of failing, so the list can be prepared before the pack ships the poses.
- **On merge**, without the pack's `poses.json` no posed skin is stamped or uploaded and the published ones are kept as they are; it says so in the log. The plain skins go out as normal. Once the pack has published it, run the *Release skins* workflow by hand (or merge a change under `skins/`, `pending/`, `tools/` or to `posed.json`) and the posed skins follow.
- Pose ids are append-only in the pack. If one ever changes, the release reports it, keeps the published skin and goes red rather than quietly re-stamping it; `--allow-pose-id-change` re-stamps when that really is intended.

A real skin's file may not contain `@` — that character marks a posed entry, which is what lets anything reading the manifest tell them apart.

## Tools

| | |
|---|---|
| `tools/validate.py` | Filename, PNG format and dimension checks. Runs on PRs and before any upload. |
| `tools/pending.py` | Pre-signed textures in `pending/`: builds them from a Mojang profile, and verifies them against Mojang. |
| `tools/posed.py --check` | Checks `posed.json` against `skins/` and the pack's `poses.json`. `--stamp` stamps one posed skin. |
| `tools/build_manifest.py --check` | Reports which skins would be uploaded. Uploads nothing, needs no API key. |
| `tools/build_manifest.py --verify` | Same, but exits non-zero if the published manifest and the images disagree. |
| `tools/build_manifest.py --upload` | Uploads changed skins and writes a new manifest. Used by CI after a merge. |

All three take `--baseline <previous manifest>`; fetch one with `gh release download --pattern manifest.json`.
| `tools/upload.py` | MineSkin v2 client. |
| `tools/classify.py` | Sorts skins into region folders from the dialogue tree plus the wiki overrides. |
| `tools/regions.py` | The region list, and the city-to-region map used for classification. |
| `tools/skinfile.py` | Resolves a path to its skin name, region and model variant. |
| `tools/seed.py` | One-time bootstrap from the old `Skins.java` enum. Kept so the seed stays reproducible. |
| `tools/skins_source.py` | Parser for that enum. |

`python -m unittest discover tests` runs the tests: stamping, `posed.json` checks, and whole releases against a stand-in for MineSkin on localhost (no key, nothing uploaded).

`build_manifest.py` refuses to **replace** more than 50 existing skins in one run, since each replacement discards a texture and signature that were working; run the release workflow with `allow_replacements` ticked (`--allow-replacements`) if that really is intended. `--force-all` is different: it re-uploads every skin. Adding new skins is not capped.

## How the server consumes this

```
https://github.com/AshleyThew/minescape-skins/releases/latest/download/manifest.json
https://github.com/AshleyThew/minescape-skins/releases/latest/download/manifest.json.sha256
```

The plugin fetches the digest first, skips the download when it already has that version, and refuses any manifest whose bytes do not hash to the published digest. It also refuses one that is suspiciously small, so a truncated download can never replace a good skin set. A copy ships inside the plugin jar as an offline fallback.

The digest is served from the same release as the file, so it proves **integrity** — that what arrived is what was published — not authenticity.

### From a browser

Release assets can't be fetched from a web page — GitHub sends no CORS header on them. So after publishing, CI also force-pushes the same two files to the orphan [`manifest`](../../tree/manifest) branch, where `raw.githubusercontent.com` serves them to web tools such as the dialogue editor:

```
https://raw.githubusercontent.com/AshleyThew/minescape-skins/manifest/manifest.json
https://raw.githubusercontent.com/AshleyThew/minescape-skins/manifest/manifest.json.sha256
```

The branch is one commit, replaced on every release, and always matches the latest release. It is a mirror, not the store.

## Setup

CI needs one repository secret:

- `MINESKIN_API_KEY` — a [MineSkin](https://mineskin.org) API key.

## History

These 499 skins were previously a 541 KB Java enum inside the server plugin, with the base64 texture blobs pasted in by hand and no source images kept anywhere. The seed recovered every PNG from Mojang's texture CDN and carried the existing texture/signature pairs across unchanged, so nothing was regenerated in the move.
