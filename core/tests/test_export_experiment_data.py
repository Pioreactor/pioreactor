# -*- coding: utf-8 -*-
# test_export_experiment_data.py
import csv
import json
import re
import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from pioreactor.actions.leader import export_experiment_data as export_experiment_data_module
from pioreactor.actions.leader.export_experiment_data import _check_export_resources
from pioreactor.actions.leader.export_experiment_data import cleanup_stale_export_artifacts
from pioreactor.actions.leader.export_experiment_data import create_timespan_clause
from pioreactor.actions.leader.export_experiment_data import export_experiment_data
from pioreactor.actions.leader.export_experiment_data import ExportResourceLimitError
from pioreactor.actions.leader.export_experiment_data import source_exists
from pioreactor.structs import Dataset
from pioreactor.version import __version__
from pioreactor.whoami import UNIVERSAL_EXPERIMENT


def test_source_exists() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER)")
    cursor = conn.cursor()

    assert source_exists(cursor, "test_table")
    assert not source_exists(cursor, "nonexistent_table")


def test_timespan_clause_uses_experiment_timestamp_index_range() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (experiment TEXT, timestamp TEXT)")
    conn.execute("CREATE INDEX test_table_ix ON test_table (experiment, timestamp)")

    timespan_clause, placeholders = create_timespan_clause(
        "2025-11-02T05:30:00.000Z",
        "2025-11-02T06:30:00.000Z",
        "timestamp",
        {"experiment": "exp1"},
    )
    query_plan = conn.execute(
        (
            "EXPLAIN QUERY PLAN SELECT * FROM test_table T "
            f"WHERE T.experiment = :experiment AND {timespan_clause}"
        ),
        placeholders,
    ).fetchall()
    plan_description = " ".join(str(row[3]) for row in query_plan)

    assert "strftime" not in timespan_clause
    assert "test_table_ix" in plan_description
    assert "timestamp>?" in plan_description
    assert "timestamp<?" in plan_description


def test_export_experiment_data_rejects_timezone_naive_bound(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="start_time must include a timezone offset"):
        export_experiment_data(
            experiment="test_experiment",
            output=(tmp_path / "test.zip").as_posix(),
            partition_by_unit=False,
            dataset_names=["test_table"],
            start_time="2025-11-02T01:30:00",
        )


@pytest.mark.parametrize("experiment", ["", cast(str, ["exp1", "exp2"])])
def test_export_experiment_data_requires_exactly_one_experiment(experiment: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Exactly one experiment must be provided"):
        export_experiment_data(
            experiment=experiment,
            dataset_names=["test_table"],
            output=(tmp_path / "test.zip").as_posix(),
        )


@pytest.fixture
def mock_load_exportable_datasets():
    mock_datasets = {
        "test_table": Dataset(
            dataset_name="test_table",
            display_name="Test Table",
            table="test_table",
            has_unit=False,
            has_experiment=False,
            description="",
            default_order_by="timestamp",
            timestamp_columns=["timestamp"],
            column_descriptions={"reading": "Rounded sensor reading"},
            column_units={"reading": "OD"},
        ),
        "test_table_with_experiment": Dataset(
            dataset_name="test_table_with_experiment",
            display_name="Test Table",
            table="test_table_with_experiment",
            has_unit=False,
            has_experiment=True,
            description="",
            default_order_by="timestamp",
            timestamp_columns=["timestamp"],
        ),
        "od_readings": Dataset(
            dataset_name="od_readings",
            display_name="Test Table",
            table="od_readings",
            has_unit=True,
            has_experiment=True,
            description="",
            default_order_by="timestamp",
            timestamp_columns=["timestamp"],
        ),
        "test_base64": Dataset(
            dataset_name="test_base64",
            display_name="Test Table",
            query="SELECT id, BASE64(data) as data FROM test_base64",
            has_unit=False,
            has_experiment=False,
            description="",
            default_order_by=None,
        ),
    }
    with patch(
        "pioreactor.actions.leader.export_experiment_data.load_exportable_datasets",
        return_value=mock_datasets,
    ) as mock:
        yield mock


@pytest.fixture
def temp_zipfile(tmpdir):
    return tmpdir.join("test.zip")


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_datasets_share_one_snapshot_while_writes_continue(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "live.sqlite"
    output = tmp_path / "data.zip"
    monkeypatch.setitem(export_experiment_data_module.config["storage"], "database", str(path))
    with closing(sqlite3.connect(path)) as writer:
        writer.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE experiments (experiment TEXT, started_at TEXT);
            CREATE TABLE test_table (timestamp TEXT, reading REAL);
            CREATE TABLE test_table_with_experiment (experiment TEXT, timestamp TEXT, reading REAL);
            INSERT INTO experiments VALUES ('exp1', '2026-01-01T00:00:00Z');
            INSERT INTO test_table VALUES ('2026-01-01T00:00:00Z', 1);
            INSERT INTO test_table_with_experiment VALUES ('exp1', '2026-01-01T00:00:00Z', 1);
            """
        )
        validate = export_experiment_data_module.validate_dataset_information

        def edit_between_datasets(dataset: Dataset, cursor: sqlite3.Cursor) -> None:
            if dataset.dataset_name == "test_table_with_experiment":
                with writer:
                    writer.execute("UPDATE test_table SET reading = 2")
                    writer.execute("UPDATE test_table_with_experiment SET reading = 2")
            validate(dataset, cursor)

        monkeypatch.setattr(
            export_experiment_data_module, "validate_dataset_information", edit_between_datasets
        )
        export_experiment_data("exp1", ["test_table", "test_table_with_experiment"], str(output))
        assert writer.execute("SELECT reading FROM test_table").fetchone() == (2,)

    with zipfile.ZipFile(output) as archive:
        readings = [
            float(next(csv.DictReader(archive.read(name).decode().splitlines()))["reading"])
            for name in archive.namelist()
            if name.endswith(".csv")
        ]
    assert readings == [1, 1]


@pytest.mark.usefixtures("mock_load_exportable_datasets")
@pytest.mark.parametrize("datasets", [["retired_plugin"], ["test_table", "retired_plugin"]])
def test_unknown_dataset_fails_entire_export(tmp_path: Path, datasets: list[str]) -> None:
    output = tmp_path / "export.zip"
    with pytest.raises(ValueError, match="Unknown export datasets: retired_plugin"):
        export_experiment_data("exp1", datasets, str(output))
    assert not output.exists()


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data(temp_zipfile) -> None:
    # Set up a temporary SQLite database with sample data
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp DATETIME, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES (1, 'John', '2025-04-16T04:51:12.858Z', 0.04742762498678758)"
    )
    conn.commit()

    # Mock the connection and logger objects
    with patch("sqlite3.connect") as mock_connect, patch.object(
        zipfile.ZipFile,
        "open",
        autospec=True,
        wraps=zipfile.ZipFile.open,
    ) as mock_zip_open:
        mock_connect.return_value = conn

        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
        )

    csv_zip_infos = [
        call.args[1]
        for call in mock_zip_open.call_args_list
        if isinstance(call.args[1], zipfile.ZipInfo) and call.args[1].filename.endswith(".csv")
    ]
    assert [zip_info.compress_level for zip_info in csv_zip_infos] == [1]

    # Check if the exported data is correct
    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # Find the file with a matching pattern
        csv_filename = None
        for filename in zf.namelist():
            if re.match(r"test_table/test_table-all_experiments-all_units-\d{14}\.csv", filename):
                csv_filename = filename
                break

        assert csv_filename is not None, "CSV file not found in the zipfile"

        with zf.open(csv_filename) as csv_file:
            content = csv_file.read().decode("utf-8").strip()
            headers, rows = content.split("\r\n")
            assert headers == "id,name,timestamp,reading,timestamp_localtime"
            values = rows.split(",")
            assert values[0] == "1"
            assert values[1] == "John"
            assert values[2] == "2025-04-16T04:51:12.858Z"
            assert values[3] == "0.047427624987"
            assert (
                values[4][:4] == "2025"
            )  # can't compare exactly since it uses datetime(ts, 'locatime') in sqlite3, and the localtime will vary between CI servers.
            assert "12.858" in values[4]


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_rounds_only_float_values(temp_zipfile) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp DATETIME, reading)")
    conn.executemany(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES (?, ?, ?, ?)",
        [
            (1, "0.30000000000000004", "2025-04-16T04:51:12.858Z", 0.1 + 0.2),
            (2, "b", "2025-04-16T04:51:13.858Z", 12345678901234567),
            (3, "c", "2025-04-16T04:51:14.858Z", "text"),
            (4, "d", "2025-04-16T04:51:15.858Z", None),
        ],
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
        )

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        (csv_filename,) = [f for f in zf.namelist() if f.endswith(".csv")]
        lines = zf.read(csv_filename).decode("utf-8").strip().split("\r\n")

    assert lines[0] == "id,name,timestamp,reading,timestamp_localtime"
    assert [line.split(",")[:4] for line in lines[1:]] == [
        ["1", "0.30000000000000004", "2025-04-16T04:51:12.858Z", "0.3"],
        ["2", "b", "2025-04-16T04:51:13.858Z", "12345678901234567"],
        ["3", "c", "2025-04-16T04:51:14.858Z", "text"],
        ["4", "d", "2025-04-16T04:51:15.858Z", ""],
    ]


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_includes_manifest_and_schema(temp_zipfile) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp DATETIME, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES "
        "(1, 'John', '2025-04-16T04:51:12.858Z', 0.1),"
        "(2, 'Ada', '2025-04-16T04:51:13.858Z', 0.2)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn

        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
        )

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        assert "manifest.json" in zf.namelist()
        assert "test_table/schema.json" in zf.namelist()

        manifest = json.loads(zf.read("manifest.json"))
        schema = json.loads(zf.read("test_table/schema.json"))

    dataset_manifest = manifest["datasets"][0]
    csv_path = dataset_manifest["csv_paths"][0]

    assert manifest["schema_version"] == 1
    assert manifest["pioreactor_version"] == __version__
    assert manifest["filters"] == {
        "experiment": "test_experiment",
        "start_time": None,
        "end_time": None,
        "partition_by_unit": False,
    }
    assert manifest["selected_datasets"] == ["test_table"]
    assert dataset_manifest["dataset_name"] == "test_table"
    assert dataset_manifest["schema_path"] == "test_table/schema.json"
    assert re.match(r"test_table/test_table-all_experiments-all_units-\d{14}\.csv", csv_path)
    assert dataset_manifest["row_count"] == 2
    assert dataset_manifest["csv_files"] == [
        {
            "path": csv_path,
            "row_count": 2,
            "partition": {"experiment": "all_experiments", "pioreactor_unit": "all_units"},
        }
    ]
    assert dataset_manifest["partition_values"] == {"experiments": [], "pioreactor_units": []}

    assert schema["schema_version"] == 1
    assert schema["dataset_name"] == "test_table"
    assert schema["default_order_by"] == "timestamp"
    assert schema["timestamp_columns"] == ["timestamp"]
    assert schema["entity_columns"] == []
    assert schema["generated_columns"] == ["timestamp_localtime"]
    assert [column["name"] for column in schema["columns"]] == [
        "id",
        "name",
        "timestamp",
        "reading",
        "timestamp_localtime",
    ]
    assert schema["columns"][3] == {
        "name": "reading",
        "generated": False,
        "description": "Rounded sensor reading",
        "unit": "OD",
    }
    assert schema["columns"][-1] == {"name": "timestamp_localtime", "generated": True}


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_writes_tmp_zip_then_renames(
    temp_zipfile,
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp DATETIME, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES (1, 'John', '2025-04-16T04:51:12.858Z', 0.1)"
    )
    conn.commit()

    tmp_zip_path = temp_zipfile.dirpath().join(".test.zip.tmp")

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
        )

    assert temp_zipfile.check(file=1)
    assert not tmp_zip_path.check()
    assert not temp_zipfile.dirpath().listdir("*.csv")


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_removes_partial_artifacts_on_failure(
    temp_zipfile,
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp DATETIME, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES (1, 'John', '2025-04-16T04:51:12.858Z', 0.1)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect, patch("zipfile.ZipFile.open", side_effect=OSError("full")):
        mock_connect.return_value = conn
        with pytest.raises(OSError, match="full"):
            export_experiment_data(
                experiment="test_experiment",
                output=temp_zipfile.strpath,
                partition_by_unit=False,
                dataset_names=["test_table"],
            )

    assert not temp_zipfile.check()
    assert not temp_zipfile.dirpath().join(".test.zip.tmp").check()
    assert not temp_zipfile.dirpath().listdir("*.csv")


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_removes_partial_artifacts_on_resource_limit(
    temp_zipfile,
) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp DATETIME, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES (1, 'John', '2025-04-16T04:51:12.858Z', 0.1)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect, patch(
        "pioreactor.actions.leader.export_experiment_data._check_export_resources",
        side_effect=[None, ExportResourceLimitError("low memory")],
    ):
        mock_connect.return_value = conn
        with pytest.raises(ExportResourceLimitError, match="low memory"):
            export_experiment_data(
                experiment="test_experiment",
                output=temp_zipfile.strpath,
                partition_by_unit=False,
                dataset_names=["test_table"],
            )

    assert not temp_zipfile.check()
    assert not temp_zipfile.dirpath().join(".test.zip.tmp").check()
    assert not temp_zipfile.dirpath().listdir("*.csv")


def test_check_export_resources_rejects_low_memory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(export_experiment_data_module, "_read_mem_available_bytes", lambda: 1)

    with pytest.raises(ExportResourceLimitError, match="available memory is low"):
        _check_export_resources(tmp_path / "export.zip", tmp_path / "pioreactor.sqlite")


def test_check_export_resources_rejects_low_export_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Usage:
        free = 1

    monkeypatch.setattr(export_experiment_data_module, "_read_mem_available_bytes", lambda: None)
    monkeypatch.setattr(export_experiment_data_module.shutil, "disk_usage", lambda _path: Usage())

    with pytest.raises(ExportResourceLimitError, match="low on free space"):
        _check_export_resources(tmp_path / "export.zip", tmp_path / "pioreactor.sqlite")


def test_check_export_resources_checks_sqlite_temp_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Usage:
        free = export_experiment_data_module.MINIMUM_EXPORT_FREE_BYTES

    output_directory = tmp_path / "exports"
    output_directory.mkdir()
    sqlite_temp_directory = tmp_path / "sqlite-temp"
    sqlite_temp_directory.mkdir()
    checked_paths: list[Path] = []

    def record_disk_usage(path: Path) -> Usage:
        checked_paths.append(Path(path))
        return Usage()

    monkeypatch.setenv("SQLITE_TMPDIR", str(sqlite_temp_directory))
    monkeypatch.setattr(export_experiment_data_module, "_read_mem_available_bytes", lambda: None)
    monkeypatch.setattr(export_experiment_data_module.shutil, "disk_usage", record_disk_usage)

    _check_export_resources(output_directory / "export.zip", tmp_path / "pioreactor.sqlite")

    assert checked_paths == [output_directory, sqlite_temp_directory]


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 51, 0), reason="WAL checkpoint NOOP requires SQLite 3.51"
)
def test_export_wal_limit_counts_only_uncheckpointed_frames(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "export #1.sqlite"
    output = tmp_path / "export.zip"
    monkeypatch.setattr(export_experiment_data_module, "_read_mem_available_bytes", lambda: None)
    with closing(sqlite3.connect(path)) as writer, closing(sqlite3.connect(path)) as reader:
        writer.executescript(
            """
            PRAGMA page_size=8192;
            PRAGMA journal_mode=WAL;
            PRAGMA wal_autocheckpoint=0;
            CREATE TABLE samples (value INTEGER);
            INSERT INTO samples VALUES (1);
            """
        )
        wal = Path(f"{path}-wal")
        allocated = wal.stat().st_size
        writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        assert wal.stat().st_size == allocated
        # Leave room for one frame, including its header.
        monkeypatch.setattr(export_experiment_data_module, "MAX_EXPORT_WAL_BYTES", 8192 + 24)
        _check_export_resources(output, path)

        writer.executescript("INSERT INTO samples VALUES (2);")
        reader.executescript("BEGIN; SELECT * FROM samples;")
        writer.executescript("INSERT INTO samples VALUES (3);")
        # The export's snapshot lets the writer checkpoint only the first frame.
        assert writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone() == (0, 2, 1)
        _check_export_resources(output, path)
        writer.executescript("INSERT INTO samples VALUES (4);")
        with pytest.raises(ExportResourceLimitError, match="SQLite WAL grew too large"):
            _check_export_resources(output, path)
        assert writer.execute("PRAGMA wal_checkpoint(NOOP)").fetchone() == (0, 3, 1)
        assert reader.execute("SELECT COUNT(*) FROM samples").fetchone() == (2,)


def test_export_wal_limit_uses_file_size_on_older_sqlite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = tmp_path / "db.sqlite"
    monkeypatch.setattr(export_experiment_data_module, "_read_mem_available_bytes", lambda: None)
    monkeypatch.setattr(export_experiment_data_module, "MAX_EXPORT_WAL_BYTES", 0)
    with closing(sqlite3.connect(path)) as writer:
        writer.executescript("PRAGMA journal_mode=WAL; CREATE TABLE samples (value INTEGER);")
        writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 46, 1))
        with pytest.raises(ExportResourceLimitError, match="SQLite WAL grew too large"):
            _check_export_resources(tmp_path / "export.zip", path)


def test_check_export_resources_rejects_large_wal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class Usage:
        free = export_experiment_data_module.MINIMUM_EXPORT_FREE_BYTES

    database_path = tmp_path / "pioreactor.sqlite"
    wal_path = tmp_path / "pioreactor.sqlite-wal"
    wal_path.write_bytes(b"0")

    monkeypatch.setattr(export_experiment_data_module, "_read_mem_available_bytes", lambda: None)
    monkeypatch.setattr(export_experiment_data_module.shutil, "disk_usage", lambda _path: Usage())
    monkeypatch.setattr(export_experiment_data_module, "MAX_EXPORT_WAL_BYTES", 0)

    with pytest.raises(ExportResourceLimitError, match="SQLite WAL grew too large"):
        _check_export_resources(tmp_path / "export.zip", database_path)


def test_cleanup_stale_export_artifacts_removes_partial_files(tmp_path) -> None:
    (tmp_path / "partial.csv").write_text("partial", encoding="utf-8")
    (tmp_path / ".export.zip.tmp").write_text("partial", encoding="utf-8")
    completed_zip = tmp_path / "export.zip"
    completed_zip.write_text("done", encoding="utf-8")

    cleanup_stale_export_artifacts(tmp_path)

    assert not (tmp_path / "partial.csv").exists()
    assert not (tmp_path / ".export.zip.tmp").exists()
    assert completed_zip.exists()


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_zip_directory_timestamp_not_1980(temp_zipfile) -> None:
    # Minimal export to produce a zip with a dataset directory entry
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp DATETIME, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES (1, 'John', '2025-04-16T04:51:12.858Z', 0.1)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
        )

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # dataset directory entry should exist and not have 1980 year
        info = zf.getinfo("test_table/")
        assert info.date_time[0] != 1980


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_zip_csv_timestamp_not_1980(temp_zipfile) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp DATETIME, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES (1, 'John', '2025-04-16T04:51:12.858Z', 0.1)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
        )

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        csv_member = next(
            name
            for name in zf.namelist()
            if re.match(r"test_table/test_table-all_experiments-all_units-\d{14}\.csv", name)
        )
        info = zf.getinfo(csv_member)
        assert info.date_time[0] != 1980


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_with_base64_data(temp_zipfile) -> None:
    # Set up a temporary SQLite database with sample data
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_base64 (id INTEGER, data BLOB)")
    conn.execute(
        "INSERT INTO test_base64 (id, data) VALUES (1, 'eyJ2b2x1bWUiOjAuNSwiZHVyYXRpb24iOjIwLjAsInN0YXRlIjoiaW5pdCJ9')"
    )

    conn.commit()

    # Mock the connection and logger objects
    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn

        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_base64"],
        )

    # Check if the exported data is correct
    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # Find the file with a matching pattern
        csv_filename = None
        for filename in zf.namelist():
            if re.match(r"test_base64/test_base64-all_experiments-all_units-\d{14}\.csv", filename):
                csv_filename = filename
                break

        assert csv_filename is not None, "CSV file not found in the zipfile"

        with zf.open(csv_filename) as csv_file:
            content = csv_file.read().decode("utf-8").strip()
            headers, rows = content.split("\r\n")
            assert headers == "id,data"
            values = rows.split(",", maxsplit=1)
            assert values[0] == "1"
            assert values[1] == '"{""volume"":0.5,""duration"":20.0,""state"":""init""}"'


def test_export_header_discovery_does_not_execute_aggregate_query(temp_zipfile) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE plugin_events (value INTEGER)")
    conn.executemany("INSERT INTO plugin_events VALUES (?)", [(1,), (2,), (3,)])

    values_aggregated = 0

    def count_aggregated_value(value: int) -> int:
        nonlocal values_aggregated
        values_aggregated += 1
        return value

    conn.create_function("COUNT_AGGREGATED_VALUE", 1, count_aggregated_value)
    plugin_dataset = Dataset(
        dataset_name="plugin_rollup",
        display_name="Plugin rollup",
        query="SELECT SUM(COUNT_AGGREGATED_VALUE(value)) AS total FROM plugin_events",
        has_unit=False,
        has_experiment=False,
        description="",
        default_order_by=None,
    )

    with patch("sqlite3.connect") as mock_connect, patch(
        "pioreactor.actions.leader.export_experiment_data.load_exportable_datasets",
        return_value={"plugin_rollup": plugin_dataset},
    ):
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["plugin_rollup"],
        )

    assert values_aggregated == 3

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        csv_filename = next(
            name for name in zf.namelist() if name.startswith("plugin_rollup/") and name.endswith(".csv")
        )
        assert zf.read(csv_filename).decode("utf-8").strip().splitlines() == ["total", "6"]


def test_export_query_dataset_evaluates_computed_columns_once_and_rounds_floats(temp_zipfile) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE plugin_events (value REAL)")
    conn.executemany("INSERT INTO plugin_events VALUES (?)", [(0.1,), (0.2,)])

    udf_calls = 0

    def add_point_two(value: float) -> float:
        nonlocal udf_calls
        udf_calls += 1
        return value + 0.2

    conn.create_function("ADD_POINT_TWO", 1, add_point_two)
    plugin_dataset = Dataset(
        dataset_name="plugin_computed",
        display_name="Plugin computed",
        query="SELECT value, ADD_POINT_TWO(value) AS shifted FROM plugin_events",
        has_unit=False,
        has_experiment=False,
        description="",
        default_order_by=None,
    )

    with patch("sqlite3.connect") as mock_connect, patch(
        "pioreactor.actions.leader.export_experiment_data.load_exportable_datasets",
        return_value={"plugin_computed": plugin_dataset},
    ):
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["plugin_computed"],
        )

    assert udf_calls == 2

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        csv_filename = next(name for name in zf.namelist() if name.endswith(".csv"))
        assert zf.read(csv_filename).decode("utf-8").strip().splitlines() == [
            "value,shifted",
            "0.1,0.3",
            "0.2,0.4",
        ]


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_with_experiment(temp_zipfile) -> None:
    # Set up a temporary SQLite database with sample data
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table_with_experiment (id INTEGER, experiment TEXT, timestamp TEXT)")
    conn.execute(
        "INSERT INTO test_table_with_experiment (id, experiment, timestamp) VALUES (1, 'test_export_experiment_data_with_experiment', '2021-09-02T00:00:00.000Z')"
    )

    conn.execute("CREATE TABLE experiments (experiment TEXT, created_at TEXT, started_at TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO experiments (experiment, created_at, started_at) VALUES ('test_export_experiment_data_with_experiment', '2021-09-01T00:00:00.000Z', '2021-09-01T12:00:00.000Z')"
    )
    conn.commit()

    # Mock the connection and logger objects
    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn

        export_experiment_data(
            experiment="test_export_experiment_data_with_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table_with_experiment"],
        )

    # Check if the exported data is correct
    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # Find the file with a matching pattern
        csv_filename = None
        for filename in zf.namelist():
            if re.match(
                r"test_table_with_experiment/test_table_with_experiment-test_export_experiment_data_with_experiment-all_units-\d{14}\.csv",
                filename,
            ):
                csv_filename = filename
                break

        assert csv_filename is not None, "CSV file not found in the zipfile"

        with zf.open(csv_filename) as csv_file:
            content = csv_file.read().decode("utf-8").strip()
            headers, rows = content.split("\r\n")
            assert headers == "id,experiment,timestamp,timestamp_localtime,hours_since_experiment_started"
            values = rows.split(",")
            assert values[0] == "1"
            assert values[1] == "test_export_experiment_data_with_experiment"
            assert values[2] == "2021-09-02T00:00:00.000Z"
            assert (
                values[3][:4] == "2021"
            )  # can't compare exactly since it uses datetime(ts, 'locatime') in sqlite3, and the localtime will vary between CI servers.
            assert values[4] == "12.0"


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_elapsed_time_preserves_milliseconds_either_side_of_start(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table_with_experiment (experiment TEXT, timestamp TEXT)")
    conn.execute("CREATE TABLE experiments (experiment TEXT, started_at TEXT)")
    conn.execute("INSERT INTO experiments VALUES ('exp1', '2026-01-01T12:00:00.600Z')")
    conn.executemany(
        "INSERT INTO test_table_with_experiment VALUES ('exp1', ?)",
        [("2026-01-01T12:00:00.100Z",), ("2026-01-01T12:00:00.600Z",), ("2026-01-01T12:00:01.101Z",)],
    )
    conn.commit()
    output = tmp_path / "data.zip"
    with patch("sqlite3.connect", return_value=conn):
        export_experiment_data("exp1", ["test_table_with_experiment"], str(output))
    with zipfile.ZipFile(output) as archive:
        name = next(n for n in archive.namelist() if n.endswith(".csv"))
        rows = csv.DictReader(archive.read(name).decode("utf-8").splitlines())
        seconds = [float(row["hours_since_experiment_started"]) * 3600 for row in rows]
    assert seconds == pytest.approx([-0.5, 0, 0.501], abs=1e-8)


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_virtual_experiment_preserves_rows_without_elapsed_time(tmp_path: Path) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table_with_experiment (id INTEGER, experiment TEXT, timestamp TEXT)")
    conn.execute("CREATE TABLE experiments (experiment TEXT, created_at TEXT, started_at TEXT NOT NULL)")
    conn.executemany(
        "INSERT INTO test_table_with_experiment VALUES (?, ?, ?)",
        [
            (1, UNIVERSAL_EXPERIMENT, "2021-09-02T00:00:00.000Z"),
            (2, UNIVERSAL_EXPERIMENT, "2021-09-02T01:00:00.000Z"),
        ],
    )
    conn.commit()
    output = tmp_path / "virtual-experiment.zip"
    with patch("sqlite3.connect", return_value=conn):
        export_experiment_data(
            experiment=UNIVERSAL_EXPERIMENT,
            output=str(output),
            partition_by_unit=False,
            dataset_names=["test_table_with_experiment"],
        )

    with zipfile.ZipFile(output) as archive:
        csv_name = next(name for name in archive.namelist() if name.endswith(".csv"))
        rows = list(csv.DictReader(archive.read(csv_name).decode("utf-8").splitlines()))
    assert [row["id"] for row in rows] == ["1", "2"]
    assert all(row["experiment"] == UNIVERSAL_EXPERIMENT for row in rows)
    assert all(row["hours_since_experiment_started"] == "" for row in rows)


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_with_partition_by_unit(temp_zipfile) -> None:
    # Set up a temporary SQLite database with sample data
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE od_readings (pioreactor_unit TEXT, experiment TEXT, od_reading REAL, timestamp TEXT)"
    )
    conn.execute(
        """
    INSERT INTO od_readings (pioreactor_unit, experiment, od_reading, timestamp) VALUES ('pio01', 'exp1', 0.1, '2021-09-01T00:00:00.000Z'),
                                                                             ('pio02', 'exp1', 0.2,  '2021-09-01T00:00:00.000Z'),
                                                                             ('pio01', 'exp1', 0.1,  '2021-09-01T00:00:10.000Z'),
                                                                             ('pio02', 'exp1', 0.21, '2021-09-01T00:00:10.000Z'),
                                                                             ('pio01', 'exp1', 0.1,  '2021-09-01T00:00:15.000Z'),
                                                                             ('pio02', 'exp1', 0.22, '2021-09-01T00:00:15.000Z'),
                                                                             ('pio02', 'exp2', 0.1,  '2021-01-01T00:00:15.000Z'),
                                                                             ('pio02', 'exp2', 0.1,  '2021-10-01T00:00:15.000Z');
    """
    )
    conn.execute("CREATE TABLE experiments (experiment TEXT, created_at TEXT, started_at TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO experiments (experiment, created_at, started_at) VALUES ('exp2', '2021-09-01T00:00:00.000Z', '2021-09-01T12:00:00.000Z')"
    )
    conn.execute(
        "INSERT INTO experiments (experiment, created_at, started_at) VALUES ('exp1', '2021-09-01T00:00:00.000Z', '2021-09-01T12:00:00.000Z')"
    )
    conn.commit()

    # Mock the connection and logger objects
    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn

        export_experiment_data(
            experiment="exp1",
            output=temp_zipfile.strpath,
            partition_by_unit=True,
            dataset_names=["od_readings"],
        )

    # Check if the exported data is correct
    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # Find the file with a matching pattern
        assert len(zf.namelist()) == 5
        assert any(name.startswith("od_readings/od_readings-exp1-pio01") for name in zf.namelist())
        assert any(name.startswith("od_readings/od_readings-exp1-pio02") for name in zf.namelist())


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_with_partition_by_unit_if_pioreactor_unit_col_doesnt_exist(
    temp_zipfile,
) -> None:
    # Set up a temporary SQLite database with sample data
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE od_readings (experiment TEXT, od_reading REAL, timestamp TEXT)")
    conn.execute(
        """
    INSERT INTO od_readings (experiment, od_reading, timestamp) VALUES ('exp1', 0.1,  '2021-09-01T00:00:00.000Z'),
                                                                       ('exp1', 0.2,  '2021-09-01T00:00:00.000Z'),
                                                                       ('exp1', 0.1,  '2021-09-01T00:00:10.000Z'),
                                                                       ('exp1', 0.21, '2021-09-01T00:00:10.000Z'),
                                                                       ('exp1', 0.1,  '2021-09-01T00:00:15.000Z'),
                                                                       ('exp1', 0.22, '2021-09-01T00:00:15.000Z'),
                                                                       ('exp2', 0.1,  '2021-01-01T00:00:15.000Z'),
                                                                       ('exp2', 0.1,  '2021-10-01T00:00:15.000Z');
    """
    )
    conn.execute("CREATE TABLE experiments (experiment TEXT, created_at TEXT, started_at TEXT NOT NULL)")
    conn.execute(
        "INSERT INTO experiments (experiment, created_at, started_at) VALUES ('exp2', '2021-09-01T00:00:00.000Z', '2021-09-01T12:00:00.000Z')"
    )
    conn.execute(
        "INSERT INTO experiments (experiment, created_at, started_at) VALUES ('exp1', '2021-09-01T00:00:00.000Z', '2021-09-01T12:00:00.000Z')"
    )
    conn.commit()

    # Mock the connection and logger objects
    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn

        export_experiment_data(
            experiment="exp1",
            output=temp_zipfile.strpath,
            partition_by_unit=True,
            dataset_names=["od_readings"],
        )

    # Check if the exported data is correct
    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # Find the file with a matching pattern
        assert len(zf.namelist()) == 4
        assert any(name.startswith("od_readings/od_readings-exp1-all_units") for name in zf.namelist())


@pytest.mark.parametrize(
    "start_time, end_time, expected",
    [
        ("2026-01-01T12:02:00Z", None, [("2026-01-01T12:02:00.000Z", 800)]),
        (None, "2026-01-01T12:01:00Z", [("2026-01-01T12:01:00.000Z", 500)]),
        ("2026-01-01T12:01:00Z", "2026-01-01T12:01:59Z", [("2026-01-01T12:01:00.000Z", 500)]),
    ],
)
def test_activity_rollup_export_filters_minute_buckets(
    tmp_path: Path, start_time: str | None, end_time: str | None, expected: list[tuple[str, int]]
) -> None:
    assets = Path(__file__).parents[2] / "packaging/shared-assets"
    db = sqlite3.connect(":memory:")
    db.executescript((assets / "sql/create_tables.sql").read_text())
    db.executescript(
        """
        INSERT INTO experiments VALUES ('exp', '2026-01-01', '2026-01-01T12:00:00.000Z', NULL);
        INSERT INTO pioreactor_unit_activity_data (experiment, pioreactor_unit, timestamp, measured_rpm)
        VALUES ('exp', 'unit1', '2026-01-01T12:01:10.000Z', 400),
               ('exp', 'unit1', '2026-01-01T12:01:30.000Z', 600),
               ('exp', 'unit1', '2026-01-01T12:02:10.000Z', 800);
        """
    )
    output = tmp_path / "rollup.zip"
    with patch("sqlite3.connect", return_value=db), patch.object(
        export_experiment_data_module, "get_dot_pioreactor_path", return_value=assets / "pioreactor"
    ):
        export_experiment_data(
            experiment="exp",
            output=str(output),
            dataset_names=["pioreactor_unit_activity_data_rollup"],
            start_time=start_time,
            end_time=end_time,
        )
    with zipfile.ZipFile(output) as archive:
        paths = json.loads(archive.read("manifest.json"))["datasets"][0]["csv_paths"]
        assert len(paths) == 1
        rows = csv.DictReader(archive.read(paths[0]).decode().splitlines())
        assert [(row["timestamp"], float(row["avg_measured_rpm"])) for row in rows] == expected


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_with_start_time(temp_zipfile) -> None:
    # Set up a temporary SQLite database with sample data spanning two timestamps
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp TEXT, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES "
        "(1, 'A', '2021-09-01T00:00:00.000Z', 0.1),"
        "(2, 'B', '2021-09-01T00:00:10.000Z', 0.2)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
            start_time="2021-09-01T00:00:10Z",
        )

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # Expect only the second row (id=2) matching start_time filter
        csv_filename = next(
            fn for fn in zf.namelist() if fn.startswith("test_table/") and fn.endswith(".csv")
        )
        with zf.open(csv_filename) as csv_file:
            content = csv_file.read().decode("utf-8").strip().splitlines()
            assert content[0] == "id,name,timestamp,reading,timestamp_localtime"
            # Only one data row should be present
            assert len(content) == 2
            values = content[1].split(",")
            assert values[0] == "2"


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_with_end_time(temp_zipfile) -> None:
    # Set up a temporary SQLite database with sample data spanning two timestamps
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp TEXT, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES "
        "(1, 'A', '2021-09-01T00:00:00.000Z', 0.1),"
        "(2, 'B', '2021-09-01T00:00:10.000Z', 0.2)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
            end_time="2021-09-01T00:00:05Z",
        )

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # Expect only the first row (id=1) matching end_time filter
        csv_filename = next(
            fn for fn in zf.namelist() if fn.startswith("test_table/") and fn.endswith(".csv")
        )
        with zf.open(csv_filename) as csv_file:
            content = csv_file.read().decode("utf-8").strip().splitlines()
            assert content[0] == "id,name,timestamp,reading,timestamp_localtime"
            # Only one data row should be present
            assert len(content) == 2
            values = content[1].split(",")
            assert values[0] == "1"


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_with_start_and_end_time(temp_zipfile) -> None:
    # Set up a temporary SQLite database with sample data spanning two timestamps
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp TEXT, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES "
        "(1, 'A', '2021-09-01T00:00:00.000Z', 0.1),"
        "(2, 'B', '2021-09-01T00:00:10.000Z', 0.2),"
        "(3, 'C', '2021-09-01T00:00:20.000Z', 0.3)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
            start_time="2021-09-01T00:00:09Z",
            end_time="2021-09-01T00:00:21Z",
        )

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        # Expect rows with id=2 and id=3 matching the time window
        csv_filename = next(
            fn for fn in zf.namelist() if fn.startswith("test_table/") and fn.endswith(".csv")
        )
        with zf.open(csv_filename) as csv_file:
            content = csv_file.read().decode("utf-8").strip().splitlines()
            assert content[0] == "id,name,timestamp,reading,timestamp_localtime"
            # Two data rows should be present
            rows = content[1:]
            assert len(rows) == 2
            ids = [row.split(",")[0] for row in rows]
            assert ids == ["2", "3"]


@pytest.mark.usefixtures("mock_load_exportable_datasets")
def test_export_experiment_data_normalizes_dst_fall_back_bounds_to_utc(temp_zipfile) -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE test_table (id INTEGER, name TEXT, timestamp TEXT, reading FLOAT)")
    conn.execute(
        "INSERT INTO test_table (id, name, timestamp, reading) VALUES "
        "(1, 'EDT', '2025-11-02T05:30:00.000Z', 0.1),"
        "(2, 'EST', '2025-11-02T06:30:00.000Z', 0.2)"
    )
    conn.commit()

    with patch("sqlite3.connect") as mock_connect:
        mock_connect.return_value = conn
        export_experiment_data(
            experiment="test_experiment",
            output=temp_zipfile.strpath,
            partition_by_unit=False,
            dataset_names=["test_table"],
            start_time="2025-11-02T01:30:00-05:00",
            end_time="2025-11-02T01:30:00-05:00",
        )

    with zipfile.ZipFile(temp_zipfile.strpath, mode="r") as zf:
        csv_filename = next(
            fn for fn in zf.namelist() if fn.startswith("test_table/") and fn.endswith(".csv")
        )
        with zf.open(csv_filename) as csv_file:
            content = csv_file.read().decode("utf-8").strip().splitlines()
            assert len(content) == 2
            assert content[1].split(",")[0] == "2"

        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["filters"]["start_time"] == "2025-11-02T06:30:00.000Z"
        assert manifest["filters"]["end_time"] == "2025-11-02T06:30:00.000Z"


@pytest.mark.usefixtures("mock_load_exportable_datasets")
@pytest.mark.parametrize("partition_by_unit", [False, True])
def test_export_first_worker_assignments(tmp_path: Path, partition_by_unit: bool) -> None:
    sql = Path(__file__).parents[2] / "packaging/shared-assets/sql"
    db = sqlite3.connect(":memory:")
    db.executescript((sql / "create_tables.sql").read_text(encoding="utf-8"))
    db.executescript((sql / "create_triggers.sql").read_text(encoding="utf-8"))
    db.executescript(
        """
        INSERT INTO experiments VALUES ('exp', '2025-01-01', '2025-01-02T00:00:00.000Z', NULL);
        INSERT INTO workers (pioreactor_unit, added_at, model_name, model_version, software_version)
        VALUES ('a', '2025-01-01', 'original', '1.0', '24.1'), ('b', '2025-01-01', 'late', '2.0', NULL);
        INSERT INTO experiment_worker_assignments VALUES ('a', 'exp', '2025-01-02');
        DELETE FROM experiment_worker_assignments;
        UPDATE workers SET model_name = 'replacement', model_version = '2.0', software_version = '25.1' WHERE pioreactor_unit = 'a';
        INSERT INTO experiment_worker_assignments VALUES ('a', 'exp', '2025-01-03'), ('b', 'exp', '2025-01-04');
        DELETE FROM experiment_worker_assignments WHERE pioreactor_unit = 'b';
        UPDATE workers SET software_version = '25.2' WHERE pioreactor_unit = 'b';
        INSERT INTO od_readings VALUES ('exp', 'a', '2025-01-04T00:00:00.000Z', 0.1, 90, 1);
        """
    )
    output = tmp_path / "export.zip"
    with patch("sqlite3.connect", return_value=db):
        export_experiment_data(
            experiment="exp",
            output=str(output),
            dataset_names=["od_readings"],
            partition_by_unit=partition_by_unit,
            start_time="2025-01-03T00:00:00.000Z",
        )
    with zipfile.ZipFile(output) as archive:
        assert json.loads(archive.read("manifest.json"))["workers_at_first_assignment"] == {
            "a": {
                "assigned_at": "2025-01-02",
                "model_name": "original",
                "model_version": "1.0",
                "software_version": "24.1",
            },
            "b": {
                "assigned_at": "2025-01-04",
                "model_name": "late",
                "model_version": "2.0",
                "software_version": None,
            },
        }


def test_history_upgrade_and_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(__file__).resolve().parents[2]
    assets = root / "packaging/shared-assets"
    database = tmp_path / "history.sqlite"
    output = tmp_path / "history.zip"
    monkeypatch.setitem(export_experiment_data_module.config["storage"], "database", str(database))
    monkeypatch.setattr(
        export_experiment_data_module, "get_dot_pioreactor_path", lambda: assets / "pioreactor"
    )
    upgrade = (root / "core/update_scripts/upcoming/update.sql").read_text()
    with closing(sqlite3.connect(database, isolation_level=None)) as db:
        db.executescript((assets / "sql/create_tables.sql").read_text())
        assert not db.execute(
            "SELECT name FROM sqlite_schema WHERE name GLOB '*_automation_settings'"
        ).fetchall()
        db.executescript("DROP TABLE job_runs; DROP TABLE job_setting_changes;")
        db.executescript(upgrade)
        db.executescript(
            """
            INSERT INTO experiments (experiment, created_at, started_at)
            VALUES ('test', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z');
            INSERT INTO job_runs (job_run_id, experiment, pioreactor_unit, job_name, job_source, started_at)
            VALUES ('run', 'test', 'unit', 'demo', 'user', '2026-12-01T01:00:00Z');
            INSERT INTO job_setting_changes (experiment, pioreactor_unit, timestamp, job_name, job_run_id,
               sequence, setting, datatype, settable, change_type, value)
            VALUES ('test', 'unit', '2026-12-01T01:00:00.000Z', 'demo', 'run', 1, 'flag', 'boolean', 1, 'initial', 'false'),
                   ('test', 'unit', '2026-12-01T01:15:00.000Z', 'demo', 'run', 2, 'other', 'integer', 0, 'initial', '1'),
                   ('test', 'unit', '2026-12-01T02:00:00.000Z', 'demo', 'run', 3, 'flag', 'boolean', 1, 'updated', 'true');
        """
        )
        db.executescript(upgrade)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE job_setting_changes SET value = NULL")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE job_setting_changes SET change_type = 'removed'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE job_setting_changes SET settable = 2")
    export_experiment_data(
        "test", ["job_runs", "job_setting_changes"], str(output), end_time="2026-12-01T01:30:00Z"
    )
    with zipfile.ZipFile(output) as archive:
        rows = {
            name.split("/")[0]: next(csv.DictReader(archive.read(name).decode().splitlines()))
            for name in archive.namelist()
            if name.endswith(".csv")
        }
    assert rows["job_runs"]["job_run_id"] == rows["job_setting_changes"]["job_run_id"] == "run"
    assert rows["job_runs"]["ended_at"] == ""
    change = rows["job_setting_changes"]
    assert change["value"] == "false"
    assert change["settable"] == "1"
    # The next change to this setting is outside the selected export window.
    assert change["effective_until"] == "2026-12-01T02:00:00.000Z"
    assert change["job_source"] == "user"
    assert change["run_started_at"] == rows["job_runs"]["started_at"]
    assert change["run_started_at_localtime"] == rows["job_runs"]["started_at_localtime"]
    assert change["run_ended_at"] == change["run_ended_at_localtime"] == ""
    assert float(change["hours_since_experiment_started"]) == 1

    # A change in the selected window keeps the metadata of a run that began before it.
    filtered = tmp_path / "filtered.zip"
    export_experiment_data(
        "test",
        ["job_setting_changes"],
        str(filtered),
        start_time="2026-12-01T01:30:00Z",
        partition_by_unit=True,
    )
    with zipfile.ZipFile(filtered) as archive:
        (path,) = [name for name in archive.namelist() if name.endswith(".csv")]
        (update,) = csv.DictReader(archive.read(path).decode().splitlines())
    assert update["value"] == "true"
    assert update["effective_until"] == ""
    assert update["timestamp_localtime"] == change["effective_until_localtime"]
    assert update["run_started_at"] == change["run_started_at"]
    assert float(update["hours_since_experiment_started"]) == 2
