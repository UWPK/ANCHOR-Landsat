"""Fixed seasonal calendars by RESOLVE biome and hemisphere."""

from calendar import monthrange

# Northern hemisphere: first and last month of target season and support pool.
MONTHS = {
    "tropical": (1, 12, 1, 12),
    "subtropical": (5, 10, 1, 12),
    "arid": (6, 9, 4, 10),
    "temperate": (6, 9, 5, 10),
    "cold": (7, 8, 6, 9),
    "mediterranean": (3, 5, 2, 6),
}


def dominant_biome(geometry):
    import ee
    from observation_cloud import connect

    connect()
    region = ee.Geometry(geometry)
    ecoregions = ee.FeatureCollection("RESOLVE/ECOREGIONS/2017").filterBounds(region)
    raster = ee.Image(0).byte().paint(ecoregions, "BIOME_NUM").rename("biome")
    areas = ee.Image.pixelArea().addBands(raster.selfMask()).reduceRegion(
        reducer=ee.Reducer.sum().group(1, "biome"), geometry=region, crs="EPSG:4326",
        scale=500, bestEffort=True, maxPixels=1000000
    ).getInfo().get("groups") or []
    if not areas:
        return None
    return int(max(areas, key=lambda item: (item["sum"], -item["biome"]))["biome"])


def group_for(biome, latitude):
    lat = abs(latitude)
    if biome in (6, 10, 11) or lat >= 60:
        return "cold"
    if biome == 12:
        return "mediterranean"
    if biome == 13:
        return "arid"
    if lat < 23.5:
        return "tropical"
    if biome in (1, 2, 3, 7, 14) or lat < 35:
        return "subtropical"
    return "temperate"


def calendar_for(geometry, latitude):
    biome = dominant_biome(geometry)
    group = group_for(biome, latitude)
    first, last, lower, upper = MONTHS[group]

    def interval(start, end):
        if latitude < 0:
            start = (start + 5) % 12 + 1
            end = (end + 5) % 12 + 1
        return [f"{start:02d}-01", f"{end:02d}-{monthrange(2001, end)[1]:02d}"]

    return dict(target=interval(first, last), search=interval(lower, upper),
                climate=group, biome=biome,
                source="RESOLVE/ECOREGIONS/2017" if biome else "latitude_fallback")
