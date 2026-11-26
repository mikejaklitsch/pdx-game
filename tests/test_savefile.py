import pytest

from pdx_game import savefile as sf

SAVE = """SAV0300
metadata={
	date=1347.4.3
	compatibility={
		locations={stockholm norrtalje enkoping }
	}
}
countries={
	tags={
		0=DUMMY
		4=DAN
		5=SWE
	}
	database={
4={
	ai_personality=ai_cautious
	country_rank_history={ {
			country_rank=rank_county
			date=1337.4.1
		} {
			country_rank=rank_duchy
			date=1340.1.1
		} }
	currency_data={
		gold=12.5
	}
	economy={
		income=3.5
		loan_capacity=400
		recent_balance={ 1 -2 3 5 }
	}
	ai_memory={
		saving_mode=High
		ai_best_proximity_candidate=236
		proximity_road_path={ 236 237 }
		building_candidates={ {
				location=236
				utility=2147483648
				building_type=mason
			} {
				location=237
				utility=1073741824
				location_to=238
				road_type=gravel_road
			} }
	}
}
5={
	currency_data={
		gold=1
	}
}
	}
}
market_manager={
	database={
0={
	center=236
	price=0.5
	goods={
		masonry={
			price=1.8
			demanded={
				Building=0.5
				Temporary=3.1
			}

			supplied={
				Production=4
			}

			supply=4
			demand=6.2
			history={ 1.7 1.8 }
		}
		stone={
			price=0.9
			supply=2
			demand=1.5
		}
	}
}
	}
}
building_manager={
	database={
7={
	type=mason
	level=1
	location=236
	owner=4
}
	}
}
construction_manager={
	database={
11={
	type=CIVIL
	country=4
	building=7
	location=236
	actual_currency_spent={
		gold=20.5
	}
}
13={
	type=ARMY
	country=5
	unit=a_footmen
	location=236
}
12={
	type=CIVIL
	country=4
	estate=nobles_estate
	building=7
	location=236
}
	}
}
"""


@pytest.fixture
def save(tmp_path, monkeypatch):
    monkeypatch.setattr(sf, "INDEX_DIR", tmp_path / "index")
    p = tmp_path / "t.eu5"
    p.write_text(SAVE)
    return sf.SaveFile(p)


def test_sections_end_by_brace_count_not_indentation(save):
    sec = save.sections()
    assert list(sec) == ["metadata", "countries", "market_manager", "building_manager", "construction_manager"]
    assert save.section_text("countries").rstrip().endswith("}")
    assert "building_manager" not in save.section_text("countries")


def test_records_and_tags(save):
    assert [i for i, _ in save.records("countries")] == [4, 5]
    assert sf.tags(save) == {0: "DUMMY", 4: "DAN", 5: "SWE"}


def test_queues_scale_utility_and_keep_roads(save):
    q = sf.queues(save)
    assert list(q) == [4]
    assert q[4][0] == {"location": "236", "utility": 2.0, "building_type": "mason"}
    assert q[4][1]["road_type"] == "gravel_road" and q[4][1]["utility"] == 1.0


def test_constructions_and_buildings(save):
    c = sf.constructions(save)
    assert c[11]["building"] == "7" and "estate" not in c[11]
    assert c[11]["spent"] == "20.5" and "spent" not in c[12]
    assert c[12]["estate"] == "nobles_estate"
    assert sf.buildings(save)[7]["type"] == "mason"
    assert c[13]["type"] == "ARMY" and c[13]["unit"] == "a_footmen"


def test_index_is_cached(save):
    save.sections()
    again = sf.SaveFile(save.path)
    assert again.sections() == save.sections()


def test_economy_reads_nested_blocks(save):
    e = sf.economy(save)
    assert e[4]["gold"] == "12.5" and e[4]["income"] == "3.5" and e[4]["loan_capacity"] == "400"
    assert e[4]["ai_personality"] == "ai_cautious"
    assert e[5]["gold"] == "1"
    # The current rank is the last entry of the history
    assert e[4]["rank"] == "rank_duchy" and "rank" not in e[5]
    # The AI margin uses the true median (mean of the two middle months)
    assert e[4]["recent_balance"] == [1.0, -2.0, 3.0, 5.0] and e[4]["recent_balance_median"] == 2.0


def test_ai_memory(save):
    m = sf.ai_memory(save)
    assert m[4]["saving_mode"] == "High" and m[4]["ai_best_proximity_candidate"] == "236"
    assert m[4]["proximity_road_path"] == [236, 237] and m[4]["queue"] == 2


def test_location_keys_follow_metadata_order(save):
    assert sf.location_keys(save) == {1: "stockholm", 2: "norrtalje", 3: "enkoping"}


def test_markets(save):
    m = sf.markets(save)
    assert m[0]["center"] == 236
    mas = m[0]["goods"]["masonry"]
    assert mas["price"] == 1.8 and mas["supply"] == 4.0 and mas["demand"] == 6.2
    # Demand by source: Temporary is construction demand
    assert mas["demanded"] == {"Building": 0.5, "Temporary": 3.1} and mas["supplied"] == {"Production": 4.0}
    assert m[0]["goods"]["stone"] == {"price": 0.9, "supply": 2.0, "demand": 1.5}
