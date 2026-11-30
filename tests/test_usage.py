"""Usage statistics: nothing is kept or sent without a yes; what's sent is counts, never writing."""

import datetime
import json

import pytest
from PySide6.QtCore import QSettings

from candle import cloud, usage


@pytest.fixture
def settings(tmp_path):
    return QSettings(str(tmp_path / "candle.ini"), QSettings.Format.IniFormat)


def test_install_id_is_made_once(settings):
    first = usage.Usage(settings).settings.value("usage/install")
    assert len(first) == 32
    assert usage.Usage(settings).settings.value("usage/install") == first


def test_nothing_is_kept_or_sent_before_a_yes(settings):
    u = usage.Usage(settings)
    u.opened()
    u.minute()
    u.words(100)
    assert u.report() is None
    assert u.total_minutes == 1          # kept on this computer only, for the donation strip
    u.consent = usage.NO
    u.minute()
    assert u.report() is None


def test_report_holds_counts_per_day(settings):
    u = usage.Usage(settings)
    u.consent = usage.YES
    u.opened()
    u.minute()
    u.minute()
    u.words(120)
    u.words(-50)                         # deleting doesn't subtract
    report = u.report()
    assert report["install"] == settings.value("usage/install")
    assert report["days"] == [{"date": usage.today(), "minutes": 2, "words": 120, "opens": 1}]
    assert set(report) == {"install", "installed", "version", "os", "channel", "language", "days"}


def test_days_that_are_over_are_forgotten_once_sent(settings):
    u = usage.Usage(settings)
    u.consent = usage.YES
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    settings.setValue("usage/days", json.dumps({yesterday: {"minutes": 5, "words": 0, "opens": 1}}))
    u.minute()
    u.sent(u.report())
    assert [d["date"] for d in u.report()["days"]] == [usage.today()]   # today grows, so it's sent again


def test_saying_no_forgets_what_was_waiting(settings):
    u = usage.Usage(settings)
    u.consent = usage.YES
    u.minute()
    u.consent = usage.NO
    u.consent = usage.YES
    assert u.report() is None


def test_donation_strip_after_ten_hours_and_again_a_month_after_closing(settings):
    u = usage.Usage(settings)
    settings.setValue("usage/minutes", usage.BANNER_AFTER_MINUTES - 1)
    assert not u.banner_due()
    u.minute()
    assert u.banner_due()
    u.banner_closed()
    assert not u.banner_due()
    later = datetime.date.today() + datetime.timedelta(days=usage.BANNER_AGAIN_DAYS)
    assert u.banner_due(later)


def test_send_posts_to_the_candle_service(settings, monkeypatch):
    calls = []
    monkeypatch.setattr(cloud, "_http", lambda method, url, **kw: calls.append((method, url, kw)) or (204, b""))
    u = usage.Usage(settings)
    u.consent = usage.YES
    u.minute()
    usage.send(u.report())
    method, url, kw = calls[0]
    assert (method, url) == ("POST", f"{cloud.API_URL}/v1/usage")
    assert kw["json_body"]["days"][0]["minutes"] == 1


def test_send_refused_raises(monkeypatch):
    monkeypatch.setattr(cloud, "_http", lambda *a, **kw: (422, b""))
    with pytest.raises(cloud.CloudError):
        usage.send({"days": []})


def test_window_banner_and_menu(qapp, monkeypatch):
    from candle.app import MainWindow
    monkeypatch.setattr(usage, "send", lambda report, timeout=20: report)   # no network in tests
    window = MainWindow()
    try:
        window.settings.setValue("usage/minutes", usage.BANNER_AFTER_MINUTES)
        window.settings.remove("usage/banner_closed")
        window.show()
        window._update_banner()
        assert window.banner.isVisible()
        window._banner_close()
        assert not window.banner.isVisible()
        window.set_usage_sharing(True)
        assert window.usage.consent == usage.YES and window.usage_action.isChecked()
        window.usage_action.setChecked(False)
        assert window.usage.consent == usage.NO
    finally:
        window.close()


def test_channel_is_candles_own_snap_not_any_snap(monkeypatch):
    monkeypatch.setenv("SNAP", "/snap/code/123")
    monkeypatch.setenv("SNAP_NAME", "code")          # started from VS Code's terminal
    assert usage.channel() == "source"
    monkeypatch.setenv("SNAP_NAME", "candle-writer")
    assert usage.channel() == "snap"
