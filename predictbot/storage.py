"""Append-only CSV storage in the synced data folder.

Layout (inside the data folder):
    captures/                      raw Bet9ja JSON, bytes unchanged
    captures/capture-records.csv   one row per selection sent for benchmarking
    selections/selections.csv      every priced, researched or rejected selection
    selections/screening.csv       every candidate screened, with the reason
    bets/bets.csv                  actual wagers (optional, separate)
    settlements/settlements.csv    results
    closing-prices/closing-prices.csv
    packs/                         research and settlement packs (JSON)
    rechecks/rechecks.csv          Bet9ja prices checked again before betting
    reviews/match-reviews.csv      operator decisions on fuzzy benchmark matches
    reviews/evidence-reviews.csv   written evidence reviews
    rules/settlement-rules.csv     confirmed settlement-rule matches
    predictbot-data.json           data-schema version and last writer
    predictbot-session.json        which laptop is running the app (synced warning)

Rows are only ever appended. A record is validated against schemas.py before
it is written; invalid records raise instead of being written. When a newer
app adds columns, the file is rewritten once with the wider header (values
unchanged, original kept in .backup/). A data folder written by a newer app
is read-only to an older one.
"""

from __future__ import annotations

import csv
import io
import time
import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import schemas

APPEND_ATTEMPTS = 3
APPEND_RETRY_SECONDS = 2.0
# 15 Nov 2026: selections.csv had grown to 118 MB and was modified every few
# minutes, so OneDrive uploaded it over and over and, from 14:58 UTC, refused
# every write to it ("Invalid argument") while the folder took new files
# fine. The kinds here are written to one file per UTC day
# (<stem>-YYYY-MM-DD.csv) from now on; the original file is never touched
# again and is read first, then every segment in date order.
SEGMENTED = {"selection"}
SEGMENT = re.compile(r"-(\d{4}-\d{2}-\d{2})$")

FILES = {
    "capture": ("captures", "capture-records.csv"),
    "selection": ("selections", "selections.csv"),
    "bet": ("bets", "bets.csv"),
    "settlement": ("settlements", "settlements.csv"),
    "closing": ("closing-prices", "closing-prices.csv"),
    "recheck": ("rechecks", "rechecks.csv"),
    "match_review": ("reviews", "match-reviews.csv"),
    "rule": ("rules", "settlement-rules.csv"),
    "evidence_review": ("reviews", "evidence-reviews.csv"),
}
# Files checked for OneDrive conflict copies besides the record files.
EXTRA_SYNCED = {("selections", "screening.csv")}
VERSION_FILE = "predictbot-data.json"
FILE_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})T\d{2}")
FILE_STAMP = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})")   # the capture time in a walker file name
SESSION_FILE = "predictbot-session.json"
SESSION_STALE = timedelta(minutes=15)
SCREENING_FIELDS = ["screened_at_utc", "pack_id", "event_id", "sport", "competition", "event_name",
                    "kickoff_utc", "status", "reason", "capture_file"]


class InvalidRecord(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


_READ_CACHE: dict = {}            # path -> {"size", "mtime", "header", "head", "rows"}: the parsed record file
_HEAD_BYTES = 4096                # the start of a file is compared on every read: unchanged + grown = rows were appended
_DIGESTS: dict = {}               # (path, size, mtime) -> sha256 of a capture file (import_captures)
UNREADABLE: dict[str, str] = {}   # path -> error, for files the OS would not hand over (e.g. OneDrive cloud-only placeholders)


def read_bytes(p: Path) -> bytes | None:
    """The file's bytes, or None when the OS refuses: a OneDrive file kept
    online-only with the client not running reads as OSError 22 on Windows."""
    try:
        raw = p.read_bytes()
    except OSError as err:
        UNREADABLE[str(p)] = f"{err.strerror or err} (errno {err.errno})"
        return None
    UNREADABLE.pop(str(p), None)
    return raw


def _read_json(p: Path) -> dict:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_atomic(p: Path, text: str) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="")
    # 1 Dec 2026: on OneDrive the replace of the session file failed once
    # with "Access is denied" (the sync client had the file open for a
    # moment) and the heartbeat thread died with it. A few short retries.
    for attempt in range(APPEND_ATTEMPTS):
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if attempt == APPEND_ATTEMPTS - 1:
                raise
            time.sleep(APPEND_RETRY_SECONDS)


class DataFolder:
    def __init__(self, root, host: str = "", app_version: str = schemas.APP_VERSION):
        self.root = Path(root)
        self.host = host or "this laptop"
        self.app_version = app_version
        self.handover_confirmed = False
        for sub in ("captures", "selections", "bets", "settlements", "closing-prices", "packs",
                    "rechecks", "reviews", "rules"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------- write guard, versions
    def data_version(self) -> int:
        return int(_read_json(self.root / VERSION_FILE).get("data_schema_version") or 1)

    def write_block(self) -> str | None:
        """Why this app must not write here right now, or None."""
        v = self.data_version()
        if v > schemas.DATA_SCHEMA_VERSION:
            return (f"this data folder was written by a newer PredictBot (data schema v{v}; this app is "
                    f"v{schemas.DATA_SCHEMA_VERSION}). Run git pull on this laptop, then restart the app.")
        conflicts = self.conflict_copies()
        if conflicts:
            return ("OneDrive sync-conflict copies found: " + ", ".join(str(c.relative_to(self.root)) for c in conflicts)
                    + ". Merge them on the Pending page before writing.")
        other = self.foreign_session()
        if other and not self.handover_confirmed:
            who, seen = other.get("host", "another laptop"), other.get("heartbeat_utc", "?")
            if other.get("released"):
                return (f"{who} is the designated writer (stopped cleanly at {seen}). Hand over on the Pending "
                        "page once OneDrive shows Up to date on both laptops.")
            return (f"{who} is the designated writer and did not stop cleanly (last seen {seen}): it may still be "
                    "running. Stop it there, wait for OneDrive, then hand over on the Pending page.")
        return None

    def _check_writable(self) -> None:
        reason = self.write_block()
        if reason:
            raise InvalidRecord("read-only: " + reason)
        vf = self.root / VERSION_FILE
        info = _read_json(vf)
        if (int(info.get("data_schema_version") or 1) < schemas.DATA_SCHEMA_VERSION
                or info.get("last_writer") != self.host or info.get("app_version") != self.app_version):
            _write_atomic(vf, json.dumps({"data_schema_version": schemas.DATA_SCHEMA_VERSION,
                                          "app_version": self.app_version, "last_writer": self.host,
                                          "updated_utc": _stamp(_now())}, indent=1))

    # ------------------------------------------------ OneDrive conflict copies
    def conflict_pairs(self) -> list[tuple[Path, Path]]:
        """(conflict copy, original) pairs. OneDrive keeps both versions on a
        sync conflict as 'name-HOST.ext' or 'name (1).ext' next to the
        original. Record files and the two state files only."""
        out = []
        for sub in {s for s, _ in FILES.values()} | {"."}:
            d = self.root / sub
            if not d.exists():
                continue
            names = ({n for s2, n in FILES.values() if s2 == sub} | {n for s2, n in EXTRA_SYNCED if s2 == sub}
                     | ({SESSION_FILE, VERSION_FILE} if sub == "." else set()))
            for kind in SEGMENTED:                       # a day's segment is an original of its own
                if FILES[kind][0] == sub:
                    names |= {q.name for q in self._segments(kind)}
            taken = set(names)
            # Longest stem first, so a copy of a segment pairs with the segment,
            # not with the base file whose stem the segment name also starts with.
            for name in sorted(names, key=lambda n: (-len(n), n)):
                stem, ext = os.path.splitext(name)
                pat = re.compile(re.escape(stem) + r"(-[A-Za-z0-9_.-]+| \(\d+\))" + re.escape(ext) + "$")
                for q in sorted(d.iterdir()):
                    if q.name not in taken and pat.match(q.name):
                        taken.add(q.name)
                        out.append((q, d / name))
        return sorted(out)

    def conflict_copies(self) -> list[Path]:
        return [c for c, _ in self.conflict_pairs()]

    def merge_conflict_copies(self) -> list[tuple[str, int]]:
        """Add each conflict copy's rows to its original and move the copy to
        .backup/. Every row of the original is kept (a correction row is
        never dropped). A row from the copy is skipped when the original
        already has the same row apart from its timestamps: the same record
        written on both laptops. Refused while another block is active."""
        if self.data_version() > schemas.DATA_SCHEMA_VERSION:
            raise InvalidRecord("read-only: the data folder is from a newer PredictBot; git pull before merging")
        if self.foreign_session() and not self.handover_confirmed:
            raise InvalidRecord("read-only: confirm the handover before merging")
        kinds = {name: kind for kind, (_, name) in FILES.items()}
        for kind in SEGMENTED:
            kinds.update({q.name: kind for q in self._segments(kind)})
        done = []
        for copy, original in self.conflict_pairs():
            if not copy.exists():
                continue
            if copy.suffix != ".csv":      # session / version state: the live file wins
                self._backup(copy, move=True)
                done.append((copy.name, 0))
                continue
            mine, theirs = self._rows(original) or ([], []), self._rows(copy) or ([], [])
            if original.name in kinds:
                unknown = [c for c in theirs[0] if c not in schemas.fields(kinds[original.name])]
                if unknown:
                    raise InvalidRecord(f"read-only: {copy.name} has columns this app does not know "
                                        f"({', '.join(unknown)}). Run git pull, then merge.")
            header = list(dict.fromkeys(mine[0] + theirs[0]))
            same = lambda r: tuple((c, r.get(c, "")) for c in header if not c.endswith("_utc"))
            seen = {same(r) for r in mine[1]}
            rows = list(mine[1])
            for r in theirs[1]:
                if same(r) not in seen:
                    seen.add(same(r))
                    rows.append(r)
            if original.exists():
                self._backup(original)
            self._write_rows(original, header, rows)
            self._backup(copy, move=True)
            done.append((copy.name, len(rows) - len(mine[1])))
        return done

    @staticmethod
    def _rows(p: Path):
        if not p.exists():
            return None
        with p.open(newline="", encoding="utf-8") as f:
            r = csv.DictReader(f)
            data = list(r)
            return (list(r.fieldnames or []), data)

    @staticmethod
    def _write_rows(p: Path, header: list, rows: list[dict]) -> None:
        tmp = p.with_name(p.name + ".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                w.writerow({c: r.get(c, "") for c in header})
        os.replace(tmp, p)

    def _backup(self, p: Path, move: bool = False) -> None:
        b = p.parent / ".backup"
        b.mkdir(exist_ok=True)
        target = b / f"{p.stem}.{_now().strftime('%Y%m%dT%H%M%S%f')}{p.suffix}"
        (shutil.move if move else shutil.copy2)(str(p), str(target))

    # ------------------------------------------- synced session (a warning)
    def session(self) -> dict:
        return _read_json(self.root / SESSION_FILE)

    def foreign_session(self) -> dict | None:
        """The marker of another laptop: it is the designated writer until the
        operator hands over here, whether or not it stopped cleanly. A
        synced marker cannot guarantee exclusive writing (both laptops can
        read a stale copy before OneDrive syncs), so the handover is explicit."""
        s = self.session()
        if s and s.get("host") != self.host:
            return s
        return None

    def claim_session(self, now: datetime | None = None) -> dict | None:
        """Mark this laptop as the one running the app. Returns the other
        laptop's marker if one was found; writes then stay blocked until the
        operator confirms the handover."""
        other = self.foreign_session()
        if other and not self.handover_confirmed:
            return other
        self._write_session(now)
        return None

    def heartbeat(self, now: datetime | None = None) -> bool:
        """Refresh this laptop's marker. If another laptop's live marker has
        replaced it, that laptop took over: stop writing and return False."""
        if self.foreign_session():
            self.handover_confirmed = False
            return False
        self._write_session(now)
        return True

    def _write_session(self, now: datetime | None) -> None:
        t = _stamp(now or _now())
        s = self.session()
        started = s.get("started_utc") if s.get("host") == self.host and not s.get("released") else t
        _write_atomic(self.root / SESSION_FILE, json.dumps({"host": self.host, "app_version": self.app_version,
                                                            "started_utc": started, "heartbeat_utc": t,
                                                            "released": False}, indent=1))

    def release_session(self, now: datetime | None = None) -> None:
        s = self.session()
        if s.get("host") == self.host:
            s.update(released=True, heartbeat_utc=_stamp(now or _now()))
            _write_atomic(self.root / SESSION_FILE, json.dumps(s, indent=1))

    def confirm_handover(self, now: datetime | None = None) -> Path:
        """The operator stopped the app on the other laptop and saw OneDrive
        finish syncing: this laptop becomes the designated writer. The record
        files are backed up first. Returns the backup folder."""
        stamp = (now or _now()).strftime("%Y%m%dT%H%M%S")
        dest = self.root / ".backup" / f"handover-{stamp}-{re.sub(r'[^A-Za-z0-9_-]', '_', self.host)}"
        dest.mkdir(parents=True, exist_ok=True)
        files = set(FILES.values()) | EXTRA_SYNCED
        for kind in SEGMENTED:
            files |= {(FILES[kind][0], q.name) for q in self._segments(kind)}
        for sub, name in sorted(files):
            src = self.root / sub / name
            if src.exists():
                (dest / sub).mkdir(exist_ok=True)
                shutil.copy2(src, dest / sub / name)
        self.handover_confirmed = True
        self._write_session(now)
        self.handover_confirmed = False
        return dest

    def path(self, kind: str) -> Path:
        """The kind's base file: the whole ledger for an unsegmented kind, the
        history before segmentation for a segmented one (see SEGMENTED)."""
        sub, name = FILES[kind]
        return self.root / sub / name

    def _segments(self, kind: str) -> list[Path]:
        """A segmented kind's day files, in date order, without the base file."""
        base = self.path(kind)
        if kind not in SEGMENTED or not base.parent.exists():
            return []
        return sorted(q for q in base.parent.glob(f"{base.stem}-????-??-??{base.suffix}")
                      if SEGMENT.search(q.stem))

    def files(self, kind: str) -> list[Path]:
        """Every file a kind's records live in, in reading order."""
        return [self.path(kind)] + self._segments(kind)

    def write_path(self, kind: str, now: datetime | None = None) -> Path:
        """The file an append goes to: today's segment for a segmented kind."""
        base = self.path(kind)
        if kind not in SEGMENTED:
            return base
        day = (now or _now()).astimezone(timezone.utc).strftime("%Y-%m-%d")
        return base.with_name(f"{base.stem}-{day}{base.suffix}")

    # ------------------------------------------------------------- records
    def read(self, kind: str) -> list[dict]:
        """Every record of a kind, the base file first and then each day
        segment in order. Parsed once per file version: the pages and every
        update step read the same files many times a minute."""
        files = self.files(kind)
        if len(files) == 1:
            return self._read_file(files[0])
        rows: list[dict] = []
        for p in files:
            rows.extend(self._read_file(p))
        return rows

    def _read_file(self, p: Path) -> list[dict]:
        try:
            st = p.stat()
        except OSError:
            return []
        # 7 Nov 2026: a 130,000-row ledger took seconds to parse and was
        # parsed on nearly every read (one cache slot for all files, and a copy
        # of every row per call). Now each file keeps its parsed rows; a file
        # that only grew (records are append-only) has just the new bytes
        # parsed; and callers get the cached rows themselves: never edit them.
        cached = _READ_CACHE.get(str(p))
        if cached and cached["size"] == st.st_size and cached["mtime"] == st.st_mtime_ns:
            return cached["rows"]
        with p.open("rb") as f:
            head = f.read(_HEAD_BYTES)
            if cached and st.st_size > cached["size"] and head == cached["head"]:
                f.seek(cached["size"])
                tail = f.read().decode("utf-8")
                if cached["ended_line"]:
                    new = list(csv.DictReader(io.StringIO(tail, newline=""), fieldnames=cached["header"]))
                    rows = cached["rows"] + new
                    _READ_CACHE[str(p)] = {"size": st.st_size, "mtime": st.st_mtime_ns, "header": cached["header"],
                                           "head": head, "rows": rows, "ended_line": tail.endswith(("\n", "\r"))}
                    return rows
            f.seek(0)
            text = f.read().decode("utf-8")
        reader = csv.DictReader(io.StringIO(text, newline=""))
        rows = list(reader)
        _READ_CACHE[str(p)] = {"size": st.st_size, "mtime": st.st_mtime_ns, "header": list(reader.fieldnames or []),
                               "head": head, "rows": rows, "ended_line": text.endswith(("\n", "\r"))}
        return rows

    def append(self, kind: str, records: list[dict]) -> int:
        if not records:
            return 0
        cols = schemas.fields(kind)
        for r in records:
            errs = schemas.validate(kind, r)
            if errs:
                raise InvalidRecord(f"{kind} record rejected by schema: {'; '.join(errs)}")
        self._check_writable()
        p = self.write_path(kind)
        self._upgrade_header(p, cols)
        new = not p.exists() or p.stat().st_size == 0
        # 15 Nov 2026: opening selections.csv for append on OneDrive failed
        # on every update with OSError 22 (the file read fine). The open is
        # retried a few times, then fails naming the file, so the console says
        # which file OneDrive is holding instead of "Invalid argument".
        for attempt in range(APPEND_ATTEMPTS):
            try:
                f = p.open("a", newline="", encoding="utf-8")
                break
            except OSError as exc:
                if attempt == APPEND_ATTEMPTS - 1:
                    raise OSError(exc.errno, f"cannot open {p} for append after {APPEND_ATTEMPTS} tries: {exc.strerror}. "
                                  "If OneDrive shows the file as online-only or syncing, right-click it and choose "
                                  "'Always keep on this device', and make sure it is not open in another program.") from exc
                time.sleep(APPEND_RETRY_SECONDS)
        with f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            if new:
                w.writeheader()
            for r in records:
                w.writerow({c: r.get(c, "") for c in cols})
        return len(records)

    def _upgrade_header(self, p: Path, cols: list[str]) -> None:
        """Older files have fewer columns. Rewrite once with the full header,
        values unchanged; refuse if the file has columns this app lacks."""
        if not p.exists() or p.stat().st_size == 0:
            return
        with p.open(newline="", encoding="utf-8") as f:
            header = next(csv.reader(f), [])
        if header == cols:
            return
        unknown = [c for c in header if c not in cols]
        if unknown:
            raise InvalidRecord(f"read-only: {p.name} has columns this app does not know ({', '.join(unknown)}); "
                                "it was written by a newer PredictBot. Run git pull, then restart.")
        rows = self._rows(p)[1]
        self._backup(p)
        self._write_rows(p, cols, rows)

    def append_screening(self, rows: list[dict]) -> None:
        self._check_writable()
        p = self.root / "selections" / "screening.csv"
        new = not p.exists()
        with p.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=SCREENING_FIELDS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerows(rows)

    def read_screening(self) -> list[dict]:
        p = self.root / "selections" / "screening.csv"
        if not p.exists():
            return []
        with p.open(newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    # ------------------------------------------------------------ captures
    def capture_files(self, extra_folders=(), since: datetime | None = None) -> list[tuple[Path, bytes]]:
        """Every bet9ja-*.json in captures/ (and any extra folders), each set of
        identical bytes read once. `since` skips files whose name dates them
        more than a day earlier (bet captures are always read)."""
        return self._files("bet9ja-*.json", extra_folders, since)

    def odds_walks(self, extra_folders=(), since: datetime | None = None) -> list[tuple[Path, bytes]]:
        """public-odds-walk-*.json files from the benchmark capture extension."""
        return self._files("public-odds-walk-*.json", extra_folders, since)

    def feed_files(self, since: datetime | None = None) -> list[tuple[Path, bytes]]:
        """polymarket-feed-*.json files saved by feeds.py."""
        return self._files("polymarket-feed-*.json", (), since)

    def result_files(self, since: datetime | None = None) -> list[tuple[Path, bytes]]:
        """polymarket-results-*.json files saved by feeds.py."""
        return self._files("polymarket-results-*.json", (), since)

    def save_capture(self, name: str, raw: bytes) -> Path:
        """Store a capture written by the app itself (e.g. a feed fetch)."""
        self._check_writable()
        p = self.root / "captures" / name
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, p)
        return p

    def ticket_files(self, extra_folders=()) -> list[tuple[Path, bytes]]:
        """Open and settled bet captures only (never the large walk files)."""
        return self._read_unique(self.paths("bet9ja-open-bets-*.json", extra_folders)
                                 + self.paths("bet9ja-settled-bets-*.json", extra_folders))

    def paths(self, pattern, extra_folders=(), since: datetime | None = None) -> list[Path]:
        """Matching files in captures/ and any extra folders, without reading
        them. `since` skips files whose name dates them more than a day
        earlier (bet captures are always kept)."""
        cutoff = (since - timedelta(days=1)).strftime("%Y-%m-%d") if since else None
        out = []
        for folder in [self.root / "captures", *map(Path, extra_folders)]:
            if not folder.exists():
                continue
            for p in sorted(folder.rglob(pattern)):
                m = FILE_DATE.search(p.name)
                if cutoff and m and m.group(1) < cutoff and not p.name.startswith(("bet9ja-open-bets", "bet9ja-settled")):
                    continue
                out.append(p)
        return out

    @staticmethod
    def _read_unique(paths) -> list[tuple[Path, bytes]]:
        seen, out = set(), []
        for p in paths:
            raw = read_bytes(p)
            if raw is None:
                continue
            try:
                st = p.stat()
                key = (str(p), st.st_size, st.st_mtime_ns)
                h = _DIGESTS.get(key) or _DIGESTS.setdefault(key, hashlib.sha256(raw).hexdigest())
            except OSError:
                h = hashlib.sha256(raw).hexdigest()
            if h not in seen:
                seen.add(h)
                out.append((p, raw))
        return out

    def _files(self, pattern, extra_folders, since):
        return self._read_unique(self.paths(pattern, extra_folders, since))

    def import_captures(self, folder) -> int:
        """Copy new bet9ja-*.json and public-odds-walk-*.json files from e.g. Downloads into captures/,
        bytes unchanged, skipping any whose content is already stored."""
        folder = Path(folder)
        if not folder.exists():
            return 0
        sources = sorted([*folder.glob("bet9ja-*.json"), *folder.glob("public-odds-walk-*.json")])
        if not sources or self.write_block():      # a read-only laptop never copies into the shared folder
            return 0
        dest = self.root / "captures"
        have = set()
        for p in dest.glob("*.json"):              # digests are remembered per file version: thousands of files on OneDrive
            try:
                st = p.stat()
            except OSError:
                continue
            key = (str(p), st.st_size, st.st_mtime_ns)
            if key not in _DIGESTS:
                raw = read_bytes(p)
                if raw is None:
                    continue
                _DIGESTS[key] = hashlib.sha256(raw).hexdigest()
            have.add(_DIGESTS[key])
        n = 0
        for src in sources:
            raw = read_bytes(src)
            if raw is None:
                continue
            h = hashlib.sha256(raw).hexdigest()
            if h in have:
                continue
            target = dest / src.name
            if target.exists():
                target = dest / f"{src.stem}.{h[:8]}.json"
            target.write_bytes(raw)
            have.add(h)
            n += 1
        return n

    # --------------------------------------------------------------- packs
    def save_pack(self, pack: dict) -> None:
        self._check_writable()
        (self.root / "packs" / f"{pack['pack_id']}.json").write_text(json.dumps(pack, indent=1), encoding="utf-8")

    def load_pack(self, kind: str, pack_id: str | None = None) -> dict | None:
        prefix = "R-" if kind == "research" else "S-"
        files = sorted((self.root / "packs").glob(prefix + "*.json"))
        if pack_id:
            files = [p for p in files if p.stem == pack_id]
        return json.loads(files[-1].read_text(encoding="utf-8")) if files else None
