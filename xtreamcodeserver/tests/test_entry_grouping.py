import datetime

import pytest

from xtreamcodeserver import (IXTreamCodeStream, XTreamCodeCategory, XTreamCodeCredentials, XTreamCodeEPGProgram, XTreamCodeEPGProgramme,
                              XTreamCodeSerie, XTreamCodeType, XTreamCodeVod)

class TestEntryGrouping:
    """Auto-generated entry ids must be case- and spacing-insensitive so that the
    same serie split across differently-formatted filenames is grouped together
    (e.g. "Malcolm in the Middle" and "Malcolm.In.The.Middle")."""

    def test_serie_id_is_case_insensitive(self):
        a = XTreamCodeSerie(name="Malcolm in the Middle")
        b = XTreamCodeSerie(name="Malcolm In The Middle")
        assert a.get_entry_id() == b.get_entry_id()

    def test_serie_id_is_spacing_insensitive(self):
        a = XTreamCodeSerie(name="Malcolm in the Middle")
        b = XTreamCodeSerie(name="Malcolm  in the   Middle")
        assert a.get_entry_id() == b.get_entry_id()

    def test_display_name_is_preserved(self):
        # Only the id is normalized, the displayed name keeps its original casing.
        serie = XTreamCodeSerie(name="Malcolm In The Middle")
        assert serie.get_name() == "Malcolm In The Middle"

    def test_different_series_keep_different_ids(self):
        a = XTreamCodeSerie(name="Malcolm in the Middle")
        b = XTreamCodeSerie(name="Breaking Bad")
        assert a.get_entry_id() != b.get_entry_id()


class TestEntryValues:

    def test_a_container_lists_its_entries_and_refuses_the_other_types(self):
        category = XTreamCodeCategory("films", XTreamCodeType.VOD)
        film = XTreamCodeVod("film", ".mkv", None)
        category.add_entry(film)
        assert list(category) == [film] and film in category and category[film] is film and len(category) == 1
        serie = XTreamCodeSerie("serie")
        with pytest.raises(ValueError):
            category.add_entry(serie)
        assert serie not in category
        with pytest.raises(ValueError):
            serie.add_season(film)

    def test_values_a_strict_player_can_read(self):
        category = XTreamCodeCategory("films", XTreamCodeType.VOD)
        film = XTreamCodeVod("film", None, None)
        category.add_entry(film)
        assert film.get_info_json()["info"]["releasedate"] == ""
        film.set_release_date(datetime.datetime(2020, 1, 5))
        film.set_added_timestamp(1700000000.75)
        film.set_rate(7.9)
        assert film.get_info_json()["info"]["releasedate"] == "2020-01-05"
        values = film.get_streams_json()
        assert (values["added"], values["rating_5based"], values["container_extension"]) == ("1700000000", "4", "")

    def test_former_names_still_work(self):
        now = datetime.datetime(2024, 1, 2, tzinfo=datetime.timezone.utc)
        assert XTreamCodeCredentials("a", "b", now - datetime.timedelta(days=1), desactive_on_expiration=False).is_active(now)
        assert XTreamCodeEPGProgram is XTreamCodeEPGProgramme

    def test_an_incomplete_implementation_is_refused_at_once(self):
        class Incomplete(IXTreamCodeStream):
            pass
        with pytest.raises(TypeError):
            Incomplete()
