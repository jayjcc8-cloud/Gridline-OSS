"""Hainan weather locations used for provincial equal-weight comparison.

Coordinates are approximate city or county seats. They are only used to build a
provincial hourly weather picture; they are not a settlement or metering source.
"""

CITIES = (
    {"adcode": "460100", "city_name": "海口市", "location_id": "HN_460100", "latitude": 20.0440, "longitude": 110.1999},
    {"adcode": "460200", "city_name": "三亚市", "location_id": "HN_460200", "latitude": 18.2528, "longitude": 109.5119},
    {"adcode": "460400", "city_name": "儋州市", "location_id": "HN_460400", "latitude": 19.5209, "longitude": 109.5808},
    {"adcode": "469001", "city_name": "五指山市", "location_id": "HN_469001", "latitude": 18.7751, "longitude": 109.5169},
    {"adcode": "469002", "city_name": "琼海市", "location_id": "HN_469002", "latitude": 19.2584, "longitude": 110.4746},
    {"adcode": "469005", "city_name": "文昌市", "location_id": "HN_469005", "latitude": 19.5431, "longitude": 110.7977},
    {"adcode": "469006", "city_name": "万宁市", "location_id": "HN_469006", "latitude": 18.7953, "longitude": 110.3897},
    {"adcode": "469007", "city_name": "东方市", "location_id": "HN_469007", "latitude": 19.0961, "longitude": 108.6537},
    {"adcode": "469021", "city_name": "定安县", "location_id": "HN_469021", "latitude": 19.6812, "longitude": 110.3592},
    {"adcode": "469022", "city_name": "屯昌县", "location_id": "HN_469022", "latitude": 19.3518, "longitude": 110.1035},
    {"adcode": "469023", "city_name": "澄迈县", "location_id": "HN_469023", "latitude": 19.7371, "longitude": 110.0049},
    {"adcode": "469024", "city_name": "临高县", "location_id": "HN_469024", "latitude": 19.9124, "longitude": 109.6878},
    {"adcode": "469025", "city_name": "白沙黎族自治县", "location_id": "HN_469025", "latitude": 19.2252, "longitude": 109.4515},
    {"adcode": "469026", "city_name": "昌江黎族自治县", "location_id": "HN_469026", "latitude": 19.2981, "longitude": 109.0556},
    {"adcode": "469027", "city_name": "乐东黎族自治县", "location_id": "HN_469027", "latitude": 18.7500, "longitude": 109.1750},
    {"adcode": "469028", "city_name": "陵水黎族自治县", "location_id": "HN_469028", "latitude": 18.5059, "longitude": 110.0372},
    {"adcode": "469029", "city_name": "保亭黎族苗族自治县", "location_id": "HN_469029", "latitude": 18.6390, "longitude": 109.7026},
    {"adcode": "469030", "city_name": "琼中黎族苗族自治县", "location_id": "HN_469030", "latitude": 19.0356, "longitude": 109.8384},
)
CITY_NAMES = {city["location_id"]: city["city_name"] for city in CITIES}
