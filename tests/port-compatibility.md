# TKLBAM port fixture

Run this test only in a disposable Podman guest. Create a dedicated fixture directory inside the guest and an empty `.tklbam-port-fixture` file within it. Keep the directory outside the source tree and private: it contains an unprotected escrow key and backup data. Install the shipped TKLBAM package, Duplicity, faketime and fakeroot, and start MariaDB in the guest. Copy this checkout into the guest, then run:

```sh
bash tests/port-compatibility.sh baseline /path/to/fixture
bash tests/port-compatibility.sh regtest /path/to/fixture
```

The file backup portion creates a full and an incremental, checks both raw restores and saves an original chain. Baseline also creates three escrow packets, dumps and restores a disposable MariaDB row, exercises a managed restore with destination Hub markers, and captures configuration, registry and cron state. Candidate mode restores both old generations, appends an incremental to a copied chain and checks the new head. Run the separate PostgreSQL and Hub/S3 fixtures as well.

The first regression run captures the shipped 1.5.8 per-case results and original references and records the observed shipped merge-userdb exception for inspection. Later runs compare each case against the original reference or the exact shipped result, except that candidate merge-userdb cases 15–17 must match their original references, and fail for changed references, missing results, a nonzero process exit, or any new difference. The shipped suite can report both `FAIL` and `OK` for the same case, so the raw log remains in the fixture. A missing candidate result is a failure; the shipped 1.5.8 case 16 exception is recorded as a baseline failure. Capture the comparator before installing a candidate. Inspect and preserve the baseline log and case outputs alongside test results.

The separate Hub and S3 fixture is `tests/port-hub-fixture.py`; its invocation and evidence are in `/home/z/projects/turnkey-release-state/tklbam-python3/hub-baseline/README.md` for this run. Database baseline evidence is in the sibling `baseline` and `postgresql-baseline` directories. Run these independent checks as part of Group 1.
