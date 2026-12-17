"""Offline integration checks for the optional membership verifier."""
from dataclasses import asdict
import datetime as dt
import json
from types import SimpleNamespace

from click.testing import CliRunner
import pytest

from lbrain import chaincheck, cli, config, identity

rv = pytest.importorskip("lbrain_teams.revocation")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from lbrain_teams import authority, issuance, cli as team
from lbrain_teams.intermediate import sign_intermediate
from lbrain_teams.root import sign_root


@pytest.fixture
def member(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("LBRAIN_TEAMS_STATE", str(state))
    monkeypatch.delenv("LBRAIN_REVOCATIONS", raising=False)
    monkeypatch.delenv("LBRAIN_ORG_CHAIN", raising=False)
    root, mid, client = (Ed25519PrivateKey.generate() for _ in range(3))
    org = authority.generate("example")
    mid_pub = mid.public_key().public_bytes_raw()
    intermediate = sign_intermediate(mid_pub, root.private_bytes_raw())
    record = sign_root(org.org, org.public_key, mid.private_bytes_raw())
    m = issuance.issue(org, "example/group/user", client.public_key().public_bytes_raw())
    records = tmp_path / "records"
    estate = records / "estate"
    estate.mkdir(parents=True)
    for path, obj in [(records / "intermediate-record.json", intermediate),
                      (estate / "org-root-example.json", record), (estate / "member-user.json", m)]:
        path.write_text(json.dumps(asdict(obj)), encoding="utf-8")
    pins = dict(root=root.public_key().public_bytes_raw().hex(), intermediate=mid_pub.hex(),
                orgs={org.org: org.public_key.hex()})

    def check():
        return chaincheck.check(m.member, m.member_public_key, records, pins=pins)

    def write(entries=(), previous=None, **kw):
        listing = rv.sign(rv.next_list(previous, org.org, entries, **kw), org.private_key)
        team._revocations_path(org.org).write_text(listing.to_json(), encoding="utf-8")
        return listing

    return SimpleNamespace(check=check, write=write, m=m, pins=pins, org=org, records=records,
                           path=state / "revocations-example.json")


def test_revoked_record_is_refused_on_both_surfaces(member, monkeypatch):
    m = member.m
    monkeypatch.setattr(identity, "IDENTITY_PATH", config.CONFIG_DIR / "identity.json")
    identity.Identity(name=m.member, address=m.member_public_key).save()
    cfg = cli.Config.load()
    cfg.estate_records_dir = str(member.records)
    cfg.estate_root_public_hex = member.pins["root"]
    cfg.estate_intermediate_public_hex = member.pins["intermediate"]
    cfg.estate_org_public_hex = f"{m.org}={member.org.public_key.hex()}"
    monkeypatch.setattr(cli.Config, "load", staticmethod(lambda: cfg))
    runner = CliRunner()
    assert "verification: verified now" in runner.invoke(cli.whoami).output
    day = dt.date.today().isoformat()
    member.write([rv.Entry(record=rv.record_hash(m), revoked=day, reason="member-left")])
    human = runner.invoke(cli.whoami)
    assert human.exit_code == 0, human.exception
    assert "verification: FAILS" in human.output
    assert f"REVOKED {day} (member-left)" in human.output
    data = json.loads(runner.invoke(cli.whoami, ["--json"]).output)["identity"]
    assert data["verification"] == chaincheck.STATE_FAILS
    assert data["chain_check"]["detail"] in human.output


def test_no_history_preserves_the_success_message(member):
    result = member.check()
    assert result["state"] == chaincheck.STATE_VERIFIED
    assert result["detail"].endswith("checked " + result["checked_at"])


@pytest.mark.parametrize("damage", ["missing", "malformed", "rollback"])
def test_an_accepted_serial_outlives_a_home(member, tmp_path, monkeypatch, damage):
    first = member.write()
    member.write(previous=first)
    assert "not revoked as of list serial 2" in member.check()["detail"]
    assert rv.seen_serial(member.org.org) == 2
    monkeypatch.setenv("LBRAIN_HOME", str(tmp_path / "other"))
    assert member.check()["state"] == chaincheck.STATE_VERIFIED
    if damage == "missing":
        member.path.rename(tmp_path / "saved")
    elif damage == "malformed":
        member.path.write_text("{", encoding="utf-8")
    else:
        member.path.write_text(first.to_json(), encoding="utf-8")
    with pytest.raises(rv.RevocationError) as err:
        team.revocation_phrase(member.m, [member.org.public_key])
    result = member.check()
    assert result["state"] == chaincheck.STATE_FAILS
    assert str(err.value) in result["detail"]


def test_override_and_stale_phrase(member, monkeypatch, tmp_path):
    monkeypatch.setenv("LBRAIN_REVOCATIONS", str(tmp_path / "custom.json"))
    member.write(today=dt.date.today() - dt.timedelta(days=40), valid_days=1)
    result = member.check()
    assert "STALE" in result["detail"]
    assert team.revocation_phrase(member.m, [member.org.public_key]) in result["detail"]


def test_missing_verdict_api_never_verifies(member, monkeypatch):
    monkeypatch.delattr(team, "load_revocations")
    assert member.check()["state"] == chaincheck.STATE_UNREACHABLE


def test_an_unpinned_local_chain_cannot_expand_the_signers(member, tmp_path, monkeypatch):
    other = authority.generate(member.m.org)
    unrelated = Ed25519PrivateKey.generate()
    root = sign_root(other.org, other.public_key, unrelated.private_bytes_raw())
    path = tmp_path / "local.json"
    path.write_text(json.dumps({"org": other.org, "records": [asdict(root)]}))
    monkeypatch.setenv("LBRAIN_ORG_CHAIN", str(path))
    listing = rv.sign(rv.next_list(None, other.org, []), other.private_key)
    member.path.write_text(listing.to_json(), encoding="utf-8")
    result = member.check()
    assert result["state"] == chaincheck.STATE_FAILS
    assert "not signed" in result["detail"]
    assert rv.seen_serial(other.org) == 0
