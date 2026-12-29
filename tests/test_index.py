"""Tests for noxkeep.index, using real encrypted files via the container."""

import dataclasses
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import noxkeep.index as index_module
from noxkeep.container import decrypt_file, encrypt_file
from noxkeep.errors import (
    FormatError,
    TamperedError,
    UnsafePathError,
    VaultError,
)
from noxkeep.index import (
    Index,
    IndexEntry,
    file_id,
    from_bytes,
    index_key,
    read_index,
    to_bytes,
    write_index,
)

MASTER_KEY = bytes(range(32))
OTHER_KEY = bytes(range(1, 33))
VAULT_ID = "0123456789abcdef" * 2
HEX32 = re.compile(r"^[0-9a-f]{32}$")


def make_entry(path, object_id, size=12, mtime_ns=123456789):
    return IndexEntry(
        path=path, object_id=object_id, size=size, mtime_ns=mtime_ns
    )


def dump(obj):
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":")
    ).encode("ascii")


def valid_dict():
    return {
        "format": "cloudvault-index",
        "version": 1,
        "vault_id": VAULT_ID,
        "generation": 7,
        "history": [],
        "files": [
            {
                "path": "docs/a.txt",
                "object": "aa" * 16,
                "size": 12,
                "mtime_ns": 123456789,
            },
            {
                "path": "b.txt",
                "object": "bb" * 16,
                "size": 0,
                "mtime_ns": 0,
            },
        ],
    }


class IndexSerializationTestCase(unittest.TestCase):
    def test_error_hierarchy(self):
        self.assertTrue(issubclass(FormatError, VaultError))
        self.assertTrue(issubclass(TamperedError, VaultError))
        self.assertTrue(issubclass(UnsafePathError, VaultError))

    def test_dataclasses_are_frozen(self):
        entry = make_entry("a.txt", "aa" * 16)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            entry.path = "other.txt"

        index = Index(vault_id=VAULT_ID, generation=1, files={})
        with self.assertRaises(dataclasses.FrozenInstanceError):
            index.generation = 2

    def test_index_key_properties(self):
        key = index_key(MASTER_KEY)
        self.assertIsInstance(key, bytes)
        self.assertEqual(len(key), 32)
        self.assertEqual(key, index_key(MASTER_KEY))
        self.assertNotEqual(key, index_key(OTHER_KEY))
        self.assertNotEqual(key, MASTER_KEY)

    # -- to_bytes / from_bytes round trips ------------------------------

    def test_round_trip_empty(self):
        index = Index(vault_id=VAULT_ID, generation=1, files={})
        data = to_bytes(index)
        self.assertEqual(json.loads(data.decode("ascii"))["files"], [])
        self.assertEqual(from_bytes(data), index)

    def test_round_trip(self):
        index = Index(
            vault_id=VAULT_ID,
            generation=7,
            files={
                "docs/a.txt": make_entry("docs/a.txt", "aa" * 16, 12, 123),
                "b.txt": make_entry("b.txt", "bb" * 16, 0, 0),
            },
        )
        self.assertEqual(from_bytes(to_bytes(index)), index)

    def test_round_trip_with_history(self):
        index = Index(
            vault_id=VAULT_ID,
            generation=7,
            files={
                "docs/a.txt": make_entry("docs/a.txt", "aa" * 16, 12, 123),
            },
            history=((1, "aa" * 16), (3, "bb" * 16), (6, "cc" * 16)),
        )
        data = to_bytes(index)
        parsed = json.loads(data.decode("ascii"))
        # JSON holds lists; the dataclass holds tuples.
        self.assertEqual(
            parsed["history"],
            [[1, "aa" * 16], [3, "bb" * 16], [6, "cc" * 16]],
        )
        result = from_bytes(data)
        self.assertEqual(result, index)
        self.assertEqual(
            result.history,
            ((1, "aa" * 16), (3, "bb" * 16), (6, "cc" * 16)),
        )

    def test_round_trip_empty_history_is_default(self):
        index = Index(vault_id=VAULT_ID, generation=1, files={})
        self.assertEqual(index.history, ())
        self.assertEqual(
            json.loads(to_bytes(index).decode("ascii"))["history"], []
        )
        self.assertEqual(from_bytes(to_bytes(index)), index)

    def test_generation_boundaries(self):
        for generation in (1, 999999999999):
            with self.subTest(generation=generation):
                index = Index(
                    vault_id=VAULT_ID, generation=generation, files={}
                )
                self.assertEqual(from_bytes(to_bytes(index)), index)

    def test_to_bytes_is_sorted_compact_and_ascii(self):
        # Insertion order is deliberately not sorted.
        index = Index(
            vault_id=VAULT_ID,
            generation=3,
            files={
                "z.txt": make_entry("z.txt", "cc" * 16),
                "a.txt": make_entry("a.txt", "dd" * 16),
            },
        )
        data = to_bytes(index)
        parsed = json.loads(data.decode("ascii"))
        self.assertEqual(
            [entry["path"] for entry in parsed["files"]],
            ["a.txt", "z.txt"],
        )
        self.assertEqual(parsed["format"], "cloudvault-index")
        self.assertEqual(parsed["version"], 1)
        self.assertEqual(parsed["vault_id"], VAULT_ID)
        self.assertEqual(parsed["generation"], 3)
        # Compact separators: no spaces in the serialised form.
        self.assertNotIn(b" ", data)
        # Deterministic regardless of dict insertion order.
        reordered = Index(
            vault_id=VAULT_ID,
            generation=3,
            files={
                "a.txt": make_entry("a.txt", "dd" * 16),
                "z.txt": make_entry("z.txt", "cc" * 16),
            },
        )
        self.assertEqual(to_bytes(reordered), data)
        self.assertEqual(to_bytes(index), data)

    def test_round_trip_non_ascii(self):
        path = "café/ü.txt"
        index = Index(
            vault_id=VAULT_ID,
            generation=2,
            files={path: make_entry(path, "ee" * 16, 5, 9)},
        )
        data = to_bytes(index)
        # Serialised form is ASCII even for non-ASCII paths.
        data.decode("ascii")
        self.assertEqual(from_bytes(data), index)

    def test_round_trip_surrogate_name(self):
        path = "a\udcff"
        index = Index(
            vault_id=VAULT_ID,
            generation=2,
            files={path: make_entry(path, "ff" * 16, 5, 9)},
        )
        data = to_bytes(index)
        data.decode("ascii")
        self.assertEqual(from_bytes(data), index)

    def test_from_bytes_accepts_unsorted_files(self):
        parsed = valid_dict()
        parsed["files"] = list(reversed(parsed["files"]))
        result = from_bytes(dump(parsed))
        self.assertEqual(result.vault_id, VAULT_ID)
        self.assertEqual(result.generation, 7)
        self.assertEqual(
            result.files["docs/a.txt"],
            make_entry("docs/a.txt", "aa" * 16, 12, 123456789),
        )
        self.assertEqual(
            result.files["b.txt"],
            make_entry("b.txt", "bb" * 16, 0, 0),
        )

    # -- from_bytes damaged input ----------------------------------------

    def test_from_bytes_not_json_or_not_object(self):
        for bad in (
            b"",
            b"not json",
            b"{unterminated",
            b"[]",
            b'"just a string"',
            b"42",
            b"null",
            b"true",
        ):
            with self.subTest(data=bad):
                with self.assertRaises(FormatError):
                    from_bytes(bad)

    def test_from_bytes_trailing_garbage(self):
        with self.assertRaises(FormatError):
            from_bytes(dump(valid_dict()) + b" garbage")

    def test_from_bytes_duplicate_top_level_field(self):
        raw = (
            b'{"format":"cloudvault-index","format":"cloudvault-index",'
            b'"version":1,"vault_id":"' + VAULT_ID.encode("ascii") + b'",'
            b'"generation":7,"history":[],"files":[]}'
        )
        with self.assertRaises(FormatError):
            from_bytes(raw)

    def test_from_bytes_duplicate_file_field(self):
        raw = (
            b'{"format":"cloudvault-index","version":1,"vault_id":"'
            + VAULT_ID.encode("ascii")
            + b'","generation":7,"history":[],"files":[{"path":"a.txt",'
              b'"path":"a.txt","object":"'
            + b"a" * 32
            + b'","size":1,"mtime_ns":2}]}'
        )
        with self.assertRaises(FormatError):
            from_bytes(raw)

    def test_from_bytes_missing_and_extra_top_level_fields(self):
        for field in (
            "format",
            "version",
            "vault_id",
            "generation",
            "history",
            "files",
        ):
            with self.subTest(missing=field):
                parsed = valid_dict()
                del parsed[field]
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

        with self.subTest(extra="extra"):
            parsed = valid_dict()
            parsed["extra"] = 1
            with self.assertRaises(FormatError):
                from_bytes(dump(parsed))

    def test_from_bytes_missing_and_extra_file_fields(self):
        for field in ("path", "object", "size", "mtime_ns"):
            with self.subTest(missing=field):
                parsed = valid_dict()
                del parsed["files"][0][field]
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

        with self.subTest(extra="extra"):
            parsed = valid_dict()
            parsed["files"][0]["extra"] = 1
            with self.assertRaises(FormatError):
                from_bytes(dump(parsed))

    def test_from_bytes_wrong_top_level_types(self):
        mutations = [
            ("format", 123),
            ("format", None),
            ("version", "1"),
            ("version", 1.0),
            ("version", True),
            ("version", None),
            ("vault_id", 123),
            ("vault_id", None),
            ("generation", "7"),
            ("generation", 7.0),
            ("generation", True),
            ("generation", None),
            ("files", {}),
            ("files", "docs/a.txt"),
            ("files", None),
        ]
        for field, value in mutations:
            with self.subTest(field=field, value=value):
                parsed = valid_dict()
                parsed[field] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_file_entry_not_object(self):
        for bad_entry in ("a.txt", 42, ["a.txt"], None):
            with self.subTest(entry=bad_entry):
                parsed = valid_dict()
                parsed["files"][0] = bad_entry
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_wrong_file_field_types(self):
        mutations = [
            ("path", 123),
            ("path", None),
            ("object", 123),
            ("object", None),
            ("size", "12"),
            ("size", 12.0),
            ("size", True),
            ("size", None),
            ("mtime_ns", "123"),
            ("mtime_ns", 123.0),
            ("mtime_ns", False),
            ("mtime_ns", None),
        ]
        for field, value in mutations:
            with self.subTest(field=field, value=value):
                parsed = valid_dict()
                parsed["files"][0][field] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_bad_format_and_version(self):
        for value in ("other", "cloudvault-index ", "", 1):
            with self.subTest(format=value):
                parsed = valid_dict()
                parsed["format"] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

        for value in (0, 2, -1, 100):
            with self.subTest(version=value):
                parsed = valid_dict()
                parsed["version"] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_bad_vault_id(self):
        for value in (
            "A" * 32,                      # upper-case hex
            "0123456789ABCDEF" * 2,       # upper-case hex
            "0" * 31,                      # too short
            "0" * 33,                      # too long
            "g" * 32,                      # not hex
            "",                            # empty
            "0123456789abcdef" * 1,       # half length
        ):
            with self.subTest(vault_id=value):
                parsed = valid_dict()
                parsed["vault_id"] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_bad_generation(self):
        for value in (0, -1, 1000000000000):
            with self.subTest(generation=value):
                parsed = valid_dict()
                parsed["generation"] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_bad_object_id(self):
        for value in ("A" * 32, "a" * 31, "a" * 33, "z" * 32, ""):
            with self.subTest(object=value):
                parsed = valid_dict()
                parsed["files"][0]["object"] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_negative_size(self):
        parsed = valid_dict()
        parsed["files"][0]["size"] = -1
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_from_bytes_duplicate_path(self):
        parsed = valid_dict()
        parsed["files"].append(
            {
                "path": "b.txt",
                "object": "cc" * 16,
                "size": 1,
                "mtime_ns": 1,
            }
        )
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_from_bytes_duplicate_object(self):
        parsed = valid_dict()
        parsed["files"].append(
            {
                "path": "other.txt",
                "object": "aa" * 16,  # already used by docs/a.txt
                "size": 1,
                "mtime_ns": 1,
            }
        )
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_from_bytes_path_is_folder_of_another(self):
        for files in (
            [
                {"path": "a", "object": "aa" * 16, "size": 1, "mtime_ns": 1},
                {"path": "a/b", "object": "bb" * 16, "size": 1, "mtime_ns": 1},
            ],
            # Folder listed second.
            [
                {"path": "a/b", "object": "bb" * 16, "size": 1, "mtime_ns": 1},
                {"path": "a", "object": "aa" * 16, "size": 1, "mtime_ns": 1},
            ],
            # Deeper nesting.
            [
                {"path": "a/b", "object": "aa" * 16, "size": 1, "mtime_ns": 1},
                {"path": "a/b/c", "object": "bb" * 16, "size": 1, "mtime_ns": 1},
            ],
        ):
            with self.subTest(files=files):
                parsed = valid_dict()
                parsed["files"] = files
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_unsafe_paths(self):
        for path in (
            "",
            ".",
            "..",
            "../x",
            "x/..",
            "/x",
            "x//y",
            "x/",
            "x/./y",
            "x\x00y",
            "a/b/../c",
        ):
            with self.subTest(path=repr(path)):
                parsed = valid_dict()
                parsed["files"] = [
                    {
                        "path": path,
                        "object": "aa" * 16,
                        "size": 1,
                        "mtime_ns": 1,
                    }
                ]
                with self.assertRaises(UnsafePathError):
                    from_bytes(dump(parsed))

    # -- from_bytes history ----------------------------------------------

    def test_from_bytes_missing_history(self):
        parsed = valid_dict()
        del parsed["history"]
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_from_bytes_history_not_a_list(self):
        for value in ({}, "history", 42, 1.0, None, True):
            with self.subTest(history=value):
                parsed = valid_dict()
                parsed["history"] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_history_too_many_pairs(self):
        parsed = valid_dict()
        parsed["generation"] = 1002
        parsed["history"] = [
            [number, f"{number:032x}"] for number in range(1, 1002)
        ]
        self.assertEqual(len(parsed["history"]), 1001)
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_from_bytes_history_maximum_pairs_ok(self):
        parsed = valid_dict()
        parsed["generation"] = 1001
        parsed["history"] = [
            [number, f"{number:032x}"] for number in range(1, 1001)
        ]
        self.assertEqual(len(parsed["history"]), 1000)
        result = from_bytes(dump(parsed))
        self.assertEqual(len(result.history), 1000)
        self.assertEqual(result.history[0], (1, f"{1:032x}"))
        self.assertEqual(result.history[-1], (1000, f"{1000:032x}"))

    def test_from_bytes_history_wrong_pair_length(self):
        for history in (
            [[]],
            [[1]],
            [[1, "aa" * 16, "extra"]],
            [[1, "aa" * 16], [2]],
            ["aa"],
            [42],
            [{"generation": 1, "id": "aa" * 16}],
            [None],
        ):
            with self.subTest(history=history):
                parsed = valid_dict()
                parsed["history"] = history
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_history_bool_as_number(self):
        for history in (
            [[True, "aa" * 16]],
            [[False, "aa" * 16]],
            [[1, "aa" * 16], [True, "bb" * 16]],
        ):
            with self.subTest(history=history):
                parsed = valid_dict()
                parsed["history"] = history
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_history_wrong_number_type(self):
        for number in ("1", 1.0, None, [1]):
            with self.subTest(number=number):
                parsed = valid_dict()
                parsed["history"] = [[number, "aa" * 16]]
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_history_bad_id(self):
        for bad_id in (
            "A" * 32,          # upper-case hex
            "aa" * 15,         # too short
            "aa" * 17,         # too long
            "g" * 32,          # not hex
            "",                # empty
            123,               # wrong type
            None,              # wrong type
            True,              # wrong type
        ):
            with self.subTest(bad_id=bad_id):
                parsed = valid_dict()
                parsed["history"] = [[1, bad_id]]
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_history_not_strictly_rising(self):
        for history in (
            [[3, "aa" * 16], [2, "bb" * 16]],
            [[2, "aa" * 16], [2, "bb" * 16]],
            [[1, "aa" * 16], [3, "bb" * 16], [3, "cc" * 16]],
            [[5, "aa" * 16], [4, "bb" * 16], [6, "cc" * 16]],
        ):
            with self.subTest(history=history):
                parsed = valid_dict()
                parsed["history"] = history
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_from_bytes_history_number_equal_or_higher_than_generation(self):
        # valid_dict() has generation 7.
        for number in (7, 8, 100, 999999999999):
            with self.subTest(number=number):
                parsed = valid_dict()
                parsed["history"] = [[number, "aa" * 16]]
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    # -- to_bytes refuses bad data ---------------------------------------

    def test_to_bytes_bad_vault_id_and_generation(self):
        for vault_id in ("A" * 32, "0" * 31, "g" * 32, "", 123):
            with self.subTest(vault_id=vault_id):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(vault_id=vault_id, generation=1, files={})
                    )
        for generation in (0, -1, 1000000000000, "1", 1.0, True, None):
            with self.subTest(generation=generation):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID, generation=generation, files={}
                        )
                    )

    def test_to_bytes_bad_entries(self):
        bad_entries = [
            make_entry("a.txt", "A" * 32),          # upper-case object id
            make_entry("a.txt", "a" * 31),          # short object id
            make_entry("a.txt", "z" * 32),          # not hex
            make_entry("a.txt", 123),               # object id wrong type
            make_entry("a.txt", "aa" * 16, size=-1),
            make_entry("a.txt", "aa" * 16, size=True),
            make_entry("a.txt", "aa" * 16, size="12"),
            make_entry("a.txt", "aa" * 16, size=12.0),
            make_entry("a.txt", "aa" * 16, mtime_ns="123"),
            make_entry("a.txt", "aa" * 16, mtime_ns=False),
            make_entry(123, "aa" * 16),             # path wrong type
        ]
        for entry in bad_entries:
            with self.subTest(entry=entry):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID,
                            generation=1,
                            files={entry.path if isinstance(entry.path, str) else "a.txt": entry},
                        )
                    )

    def test_to_bytes_duplicate_object(self):
        index = Index(
            vault_id=VAULT_ID,
            generation=1,
            files={
                "a.txt": make_entry("a.txt", "aa" * 16),
                "b.txt": make_entry("b.txt", "aa" * 16),
            },
        )
        with self.assertRaises(FormatError):
            to_bytes(index)

    def test_to_bytes_path_is_folder_of_another(self):
        index = Index(
            vault_id=VAULT_ID,
            generation=1,
            files={
                "a": make_entry("a", "aa" * 16),
                "a/b": make_entry("a/b", "bb" * 16),
            },
        )
        with self.assertRaises(FormatError):
            to_bytes(index)

    def test_to_bytes_unsafe_paths(self):
        for path in ("", "..", "../x", "/x", "x//y", "x/", "x/./y"):
            with self.subTest(path=repr(path)):
                index = Index(
                    vault_id=VAULT_ID,
                    generation=1,
                    files={path: make_entry(path, "aa" * 16)},
                )
                with self.assertRaises(UnsafePathError):
                    to_bytes(index)

    # -- to_bytes history -------------------------------------------------

    def test_to_bytes_history_not_a_sequence_of_pairs(self):
        for history in ("history", 42, 1.0, None, True, {"1": "aa" * 16}):
            with self.subTest(history=history):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID,
                            generation=7,
                            files={},
                            history=history,
                        )
                    )

    def test_to_bytes_history_too_many_pairs(self):
        history = tuple(
            (number, f"{number:032x}") for number in range(1, 1002)
        )
        self.assertEqual(len(history), 1001)
        with self.assertRaises(FormatError):
            to_bytes(
                Index(
                    vault_id=VAULT_ID,
                    generation=1002,
                    files={},
                    history=history,
                )
            )

    def test_to_bytes_history_wrong_pair_length(self):
        for history in (
            ((),),
            ((1,),),
            ((1, "aa" * 16, "extra"),),
            ((1, "aa" * 16), (2,)),
            ("aa",),
            (42,),
            (None,),
        ):
            with self.subTest(history=history):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID,
                            generation=7,
                            files={},
                            history=history,
                        )
                    )

    def test_to_bytes_history_bool_as_number(self):
        for history in (
            ((True, "aa" * 16),),
            ((False, "aa" * 16),),
            ((1, "aa" * 16), (True, "bb" * 16)),
        ):
            with self.subTest(history=history):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID,
                            generation=7,
                            files={},
                            history=history,
                        )
                    )

    def test_to_bytes_history_wrong_number_type(self):
        for number in ("1", 1.0, None):
            with self.subTest(number=number):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID,
                            generation=7,
                            files={},
                            history=((number, "aa" * 16),),
                        )
                    )

    def test_to_bytes_history_bad_id(self):
        for bad_id in (
            "A" * 32,
            "aa" * 15,
            "aa" * 17,
            "g" * 32,
            "",
            123,
            None,
            True,
        ):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID,
                            generation=7,
                            files={},
                            history=((1, bad_id),),
                        )
                    )

    def test_to_bytes_history_not_strictly_rising(self):
        for history in (
            ((3, "aa" * 16), (2, "bb" * 16)),
            ((2, "aa" * 16), (2, "bb" * 16)),
            ((1, "aa" * 16), (3, "bb" * 16), (3, "cc" * 16)),
        ):
            with self.subTest(history=history):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID,
                            generation=7,
                            files={},
                            history=history,
                        )
                    )

    def test_to_bytes_history_number_equal_or_higher_than_generation(self):
        for number in (7, 8, 100):
            with self.subTest(number=number):
                with self.assertRaises(FormatError):
                    to_bytes(
                        Index(
                            vault_id=VAULT_ID,
                            generation=7,
                            files={},
                            history=((number, "aa" * 16),),
                        )
                    )


class FolderTests(unittest.TestCase):
    def test_round_trip_with_folders(self):
        index = Index(
            vault_id=VAULT_ID,
            generation=2,
            files={
                "docs/a.txt": make_entry("docs/a.txt", "aa" * 16, 12, 123),
            },
            folders=("docs", "empty", "docs/sub"),
        )
        data = to_bytes(index)
        parsed = json.loads(data.decode("ascii"))
        self.assertEqual(parsed["version"], 2)
        self.assertEqual(
            parsed["folders"], ["docs", "docs/sub", "empty"]
        )
        result = from_bytes(data)
        self.assertEqual(result.folders, ("docs", "docs/sub", "empty"))
        self.assertEqual(result.files, index.files)

    def test_folder_order_does_not_matter_for_bytes(self):
        files = {
            "docs/a.txt": make_entry("docs/a.txt", "aa" * 16, 12, 123),
        }
        first = Index(
            vault_id=VAULT_ID, generation=2, files=files,
            folders=("empty", "docs"),
        )
        second = Index(
            vault_id=VAULT_ID, generation=2, files=files,
            folders=("docs", "empty"),
        )
        self.assertEqual(to_bytes(first), to_bytes(second))

    def test_without_folders_version_1_and_no_key(self):
        index = Index(
            vault_id=VAULT_ID, generation=1, files={}, folders=()
        )
        parsed = json.loads(to_bytes(index).decode("ascii"))
        self.assertEqual(parsed["version"], 1)
        self.assertNotIn("folders", parsed)

    def test_version_1_with_folders_refused(self):
        parsed = valid_dict()
        parsed["folders"] = ["docs"]
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_version_2_without_folders_refused(self):
        parsed = valid_dict()
        parsed["version"] = 2
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_version_2_bad_folders_refused(self):
        for value in ([], "docs", 42, None, True, [123], ["docs", 1]):
            with self.subTest(folders=value):
                parsed = valid_dict()
                parsed["version"] = 2
                parsed["folders"] = value
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_version_2_duplicate_folder_refused(self):
        parsed = valid_dict()
        parsed["version"] = 2
        parsed["folders"] = ["docs", "docs"]
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_version_2_unsafe_folder_refused(self):
        for folder in ("../x", "a//b", ""):
            with self.subTest(folder=repr(folder)):
                parsed = valid_dict()
                parsed["version"] = 2
                parsed["folders"] = [folder]
                with self.assertRaises(UnsafePathError):
                    from_bytes(dump(parsed))

    def test_version_2_folder_that_is_a_file_refused(self):
        parsed = valid_dict()
        parsed["version"] = 2
        parsed["folders"] = ["docs/a.txt"]
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_version_2_file_above_folder_refused(self):
        parsed = valid_dict()
        parsed["version"] = 2
        parsed["folders"] = ["b.txt/sub"]
        with self.assertRaises(FormatError):
            from_bytes(dump(parsed))

    def test_version_3_and_true_refused(self):
        for version in (3, True):
            with self.subTest(version=version):
                parsed = valid_dict()
                parsed["version"] = version
                parsed["folders"] = ["docs"]
                with self.assertRaises(FormatError):
                    from_bytes(dump(parsed))

    def test_folder_with_files_and_nested_folders_accepted(self):
        parsed = valid_dict()
        parsed["version"] = 2
        parsed["folders"] = ["docs/sub", "docs"]
        result = from_bytes(dump(parsed))
        self.assertEqual(result.folders, ("docs", "docs/sub"))
        index = Index(
            vault_id=VAULT_ID,
            generation=7,
            files={
                "docs/a.txt": make_entry(
                    "docs/a.txt", "aa" * 16, 12, 123456789
                ),
                "b.txt": make_entry("b.txt", "bb" * 16, 0, 0),
            },
            folders=("docs", "docs/sub"),
        )
        self.assertEqual(from_bytes(to_bytes(index)), index)


class IndexFileTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()

    def assert_work_empty(self):
        self.assertEqual(list(self.work.iterdir()), [])

    def sample_index(self):
        return Index(
            vault_id=VAULT_ID,
            generation=4,
            files={
                "docs/a.txt": make_entry("docs/a.txt", "aa" * 16, 12, 123),
                "b.txt": make_entry("b.txt", "bb" * 16, 0, 0),
            },
        )

    def test_write_read_round_trip(self):
        index = self.sample_index()
        target = self.root / "4.cvlt"

        returned_id = write_index(index, target, MASTER_KEY, self.work)

        self.assertRegex(returned_id, HEX32)
        self.assertEqual(returned_id, file_id(target))
        self.assert_work_empty()

        read_index_result, read_id = read_index(target, MASTER_KEY, self.work)
        self.assertEqual(read_index_result, index)
        self.assertEqual(read_id, returned_id)
        self.assertEqual(read_id, file_id(target))
        self.assert_work_empty()

    def test_write_read_round_trip_empty(self):
        index = Index(vault_id=VAULT_ID, generation=1, files={})
        target = self.root / "1.cvlt"
        returned_id = write_index(index, target, MASTER_KEY, self.work)
        self.assert_work_empty()

        result, read_id = read_index(target, MASTER_KEY, self.work)
        self.assertEqual(result, index)
        self.assertEqual(read_id, returned_id)
        self.assertEqual(read_id, file_id(target))
        self.assert_work_empty()

    def test_write_read_round_trip_non_ascii_and_surrogate(self):
        files = {}
        for path, object_id in (
            ("café/ü.txt", "cc" * 16),
            ("a\udcff", "dd" * 16),
        ):
            files[path] = make_entry(path, object_id, 5, 9)
        index = Index(vault_id=VAULT_ID, generation=2, files=files)

        target = self.root / "2.cvlt"
        returned_id = write_index(index, target, MASTER_KEY, self.work)
        result, read_id = read_index(target, MASTER_KEY, self.work)

        self.assertEqual(result, index)
        self.assertEqual(read_id, returned_id)
        self.assertEqual(read_id, file_id(target))
        self.assert_work_empty()

    def test_written_file_is_not_plain_json(self):
        target = self.root / "4.cvlt"
        write_index(self.sample_index(), target, MASTER_KEY, self.work)
        self.assertNotEqual(target.read_bytes(), to_bytes(self.sample_index()))

    def test_write_bad_index_leaves_work_empty(self):
        bad = Index(vault_id=VAULT_ID, generation=0, files={})
        with self.assertRaises(FormatError):
            write_index(bad, self.root / "bad.cvlt", MASTER_KEY, self.work)
        self.assert_work_empty()

    def test_an_index_that_could_not_be_read_is_not_written(self):
        index = self.sample_index()
        size = len(to_bytes(index))
        target = self.root / "index.cvlt"
        with patch.object(index_module, "_MAX_INDEX_SIZE", size - 1):
            with self.assertRaisesRegex(FormatError, "too large"):
                write_index(index, target, MASTER_KEY, self.work)
        self.assertFalse(target.exists())
        self.assertEqual(list(self.work.iterdir()), [])
        with patch.object(index_module, "_MAX_INDEX_SIZE", size):
            write_index(index, target, MASTER_KEY, self.work)
            read_index(target, MASTER_KEY, self.work)

    def test_read_ordinary_encrypted_file_refused(self):
        plain = self.root / "plain.txt"
        plain.write_bytes(b"just an ordinary file")
        encrypted = self.root / "plain.cvlt"
        encrypt_file(plain, encrypted, MASTER_KEY, "plain.txt")

        # The file itself decrypts fine with the master key, so the refusal
        # below is because it is not an index (different key).
        decoded = self.root / "decoded.txt"
        decrypt_file(encrypted, decoded, MASTER_KEY)
        self.assertEqual(decoded.read_bytes(), b"just an ordinary file")

        with self.assertRaises(TamperedError):
            read_index(encrypted, MASTER_KEY, self.work)
        self.assert_work_empty()

    def test_read_changed_bytes_refused(self):
        target = self.root / "4.cvlt"
        write_index(self.sample_index(), target, MASTER_KEY, self.work)

        data = bytearray(target.read_bytes())
        data[-1] ^= 0xFF
        target.write_bytes(bytes(data))

        with self.assertRaises(TamperedError):
            read_index(target, MASTER_KEY, self.work)
        self.assert_work_empty()

    def test_read_wrong_key_refused(self):
        target = self.root / "4.cvlt"
        write_index(self.sample_index(), target, MASTER_KEY, self.work)

        with self.assertRaises(TamperedError):
            read_index(target, OTHER_KEY, self.work)
        self.assert_work_empty()

    def test_read_plain_text_refused(self):
        target = self.root / "not-encrypted.bin"
        target.write_bytes(b"this is not an encrypted file at all")
        with self.assertRaises(FormatError):
            read_index(target, MASTER_KEY, self.work)
        self.assert_work_empty()


class FileIdTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def encrypted_file(self, name="file.cvlt"):
        source = self.root / "source.txt"
        source.write_bytes(b"file id source")
        target = self.root / name
        encrypt_file(source, target, MASTER_KEY, "source.txt")
        return target

    def test_file_id_matches_bytes_5_to_20(self):
        target = self.encrypted_file()
        expected = target.read_bytes()[5:21].hex()
        self.assertEqual(file_id(target), expected)
        self.assertRegex(file_id(target), HEX32)

    def test_file_id_short_files(self):
        for data in (b"", b"short", b"\x00" * 20):
            with self.subTest(data=data):
                path = self.root / "short.bin"
                path.write_bytes(data)
                with self.assertRaises(FormatError):
                    file_id(path)

    def test_file_id_wrong_magic(self):
        path = self.root / "wrong-magic.bin"
        path.write_bytes(b"\x00" * 21)
        with self.assertRaises(FormatError):
            file_id(path)

    def test_file_id_not_a_regular_file(self):
        with self.assertRaises(FileNotFoundError):
            file_id(self.root / "missing.bin")
        with self.assertRaises(FormatError):
            file_id(self.root)  # a directory


if __name__ == "__main__":
    unittest.main()
