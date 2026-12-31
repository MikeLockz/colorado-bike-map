import argparse
import datetime
import hashlib
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from graph_cache import UNIFIED_GRAPH_ID, UNIFIED_SERVICE_BBOX, invalidate_graph_cache


SOURCE_PRIORITY_CITY = 10
SOURCE_PRIORITY_CITY_HIN = 12
SOURCE_PRIORITY_CITY_STREET = 15
SOURCE_PRIORITY_COUNTY = 20
SOURCE_PRIORITY_COUNTY_STREET = 25
SOURCE_PRIORITY_REGIONAL_HIN = 28
SOURCE_PRIORITY_REGIONAL = 30

# Padded envelope around UNIFIED_SERVICE_BBOX for county/regional GIS queries (min_lon, min_lat, max_lon, max_lat)
REGIONAL_QUERY_BBOX = (
    UNIFIED_SERVICE_BBOX[1] - 0.02,
    UNIFIED_SERVICE_BBOX[0] - 0.02,
    UNIFIED_SERVICE_BBOX[3] + 0.02,
    UNIFIED_SERVICE_BBOX[2] + 0.02,
)

BOULDER_DATASETS = {
    "boulder_bike_stress_data.json": "https://opendata.arcgis.com/datasets/e20bc9b72c3b4d0fac167d722a7cf1b7_0.geojson",
    "boulder_bike_offstreet_data.json": "https://opendata.arcgis.com/datasets/8cae0bbbd3154abe8264fa349b8f245f_0.geojson",
    "boulder_playground_data.json": "https://opendata.arcgis.com/datasets/b1297c2328b343528f70dfd78c6de459_1.geojson",
}

BROOMFIELD_TRAILS_ITEM_ID = "a3e0fb66f336431d8de7a72e143e2ee7"
BROOMFIELD_TRAILS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Trails/FeatureServer/0/query"
BROOMFIELD_TRAILS_CACHE = "broomfield_bike_offstreet_data.json"
BROOMFIELD_STREETS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Streets/FeatureServer/0/query"
BROOMFIELD_BIKE_LANES_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Bike_Lanes/FeatureServer/0/query"
BROOMFIELD_LOW_STRESS_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/Low_Stress_Network/FeatureServer/0/query"
BROOMFIELD_PARKS_SITES_URL = "https://services1.arcgis.com/vXSRPZbyyOmH9pek/arcgis/rest/services/OpenspaceParksTrails/FeatureServer/2/query"
BROOMFIELD_STRESS_CACHE = "broomfield_bike_stress_data.json"
BROOMFIELD_PLAYGROUNDS_CACHE = "broomfield_playground_data.json"
ARCGIS_PAGE_SIZE = 1000

# Boulder County GIS (County tier: priority 20)
BOULDER_COUNTY_STREETS_URL = "https://maps.bouldercounty.org/arcgis/rest/services/Transportation/STREETS/MapServer/0/query"
BOULDER_COUNTY_BIKELINKS_URL = "https://maps.bouldercounty.org/arcgis/rest/services/Community/BikeLinksWeb/MapServer/1/query"
BOULDER_COUNTY_MULTIMODAL_TRAILS_URL = "https://amsagsprod1-bouldercounty.msappproxy.net/server/rest/services/PW/genMultimodal_Trails/FeatureServer/0/query"
BOULDER_COUNTY_REGIONAL_TRAILS_URL = "https://amsagsprod1-bouldercounty.msappproxy.net/server/rest/services/POS/RegionalTrails/FeatureServer/0/query"
BOULDER_COUNTY_POS_TRAILS_URL = "https://amsagsprod1-bouldercounty.msappproxy.net/server/rest/services/POS/Trails/FeatureServer/0/query"
BOULDER_COUNTY_STRESS_CACHE = "boulder_county_bike_stress_data.json"
BOULDER_COUNTY_OFFSTREET_CACHE = "boulder_county_bike_offstreet_data.json"

# DRCOG Regional Bicycle Facility Inventory (Regional tier: priority 30)
DRCOG_BIKE_INVENTORY_URL = "https://gis.drcog.org/server/rest/services/RDC/bicycle_facility_inventory/MapServer/0/query"
DRCOG_STRESS_CACHE = "drcog_bike_stress_data.json"
DRCOG_OFFSTREET_CACHE = "drcog_bike_offstreet_data.json"

# DRCOG Bicycle & Pedestrian Counts + Active Transportation Corridors (Calibration & inspection)
DRCOG_BIKE_COUNTS_URL = "https://gis.drcog.org/server/rest/services/RDC/BICYCLE_AND_PEDESTRIAN_COUNTS/MapServer/0/query"
DRCOG_BIKE_COUNTS_CACHE = "drcog_bike_counts.json"
DRCOG_ACTIVE_CORRIDORS_URL = "https://gis.drcog.org/server/rest/services/RDC/ACTIVE_TRANSPORTATION_CORRIDORS/MapServer/0/query"
DRCOG_ACTIVE_CORRIDORS_CACHE = "drcog_active_corridors.json"

# DRCOG 2024 Regional Planimetrics Edge-of-Pavement Polygons (High-zoom road curbs & medians)
DRCOG_PAVEMENT_POLYGONS_URL = "https://gis.drcog.org/server/rest/services/RDC/PLANIMETRICS_2024_EDGE_PAVEMENT_POLYGON_TOTAL/MapServer/0/query"
DRCOG_PAVEMENT_CACHE = "drcog_pavement_polygons.json"

# DRCOG Regional High Injury Network & Traffic Signals (Regional tier: priority 28 / crossing signals)
DRCOG_HIN_URL = "https://gis.drcog.org/server/rest/services/RDC/DRCOG_REGIONAL_HIGH_INJURY_NETWORK_AND_CRITICAL_CORRIDORS/MapServer/0/query"
DRCOG_TRAFFIC_SIGNALS_URL = "https://gis.drcog.org/server/rest/services/RDC/TRAFFIC_SIGNALS/MapServer/0/query"
DRCOG_TRAFFIC_SIGNALS_CACHE = "drcog_traffic_signals.json"

# COTREX Trails (Colorado Parks & Wildlife — Regional tier: priority 30)
COTREX_TRAILS_URL = "https://services5.arcgis.com/ttNGmDvKQA7oeDQ3/arcgis/rest/services/COTREXTrails/FeatureServer/0/query"
COTREX_OFFSTREET_CACHE = "cotrex_bike_offstreet_data.json"

# City & County of Denver GIS (City tier: priority 10 / HIN 12 / Streets 15)
DENVER_BIKE_FACILITIES_URL = "https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/Denver_Bicycle_Facilities_ODC/FeatureServer/450/query"
DENVER_PARK_TRAILS_URL = "https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/ODC_TRANS_PARKTRAILSWALKS_L/FeatureServer/140/query"
DENVER_UNPAVED_TRAILS_URL = "https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/ODC_TRANS_UNPAVEDTRAILS_L/FeatureServer/148/query"
DENVER_STREETS_URL = "https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/ODC_TRANS_STREET_L/FeatureServer/145/query"
DENVER_HIN_URL = "https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/ODC_TRANS_HIN_L/FeatureServer/326/query"
DENVER_PLAYGROUNDS_URL = "https://services1.arcgis.com/zdB7qR0BtYrg0Xpl/arcgis/rest/services/ODC_PARK_PLAYGROUNDS_A/FeatureServer/91/query"
DENVER_STRESS_CACHE = "denver_bike_stress_data.json"
DENVER_OFFSTREET_CACHE = "denver_bike_offstreet_data.json"
DENVER_PLAYGROUNDS_CACHE = "denver_playground_data.json"

# City of Westminster GIS (City tier: priority 10 / Streets 15)
WESTMINSTER_TRAILS_URL = "https://maps.cityofwestminster.us/server/rest/services/OpenSpace/CityTrails/MapServer/1/query"
WESTMINSTER_BIKE_LANES_URL = "https://maps.cityofwestminster.us/server/rest/services/Transportation/OnStreetBikeLanes/MapServer/0/query"
WESTMINSTER_STREETS_URL = "https://maps.cityofwestminster.us/server/rest/services/Transportation/StreetCenterlines/MapServer/0/query"
WESTMINSTER_PLAYGROUNDS_URL = "https://maps.cityofwestminster.us/server/rest/services/Parks/Playgrounds/MapServer/0/query"
WESTMINSTER_STRESS_CACHE = "westminster_bike_stress_data.json"
WESTMINSTER_OFFSTREET_CACHE = "westminster_bike_offstreet_data.json"
WESTMINSTER_PLAYGROUNDS_CACHE = "westminster_playground_data.json"

# City of Arvada GIS (City tier: priority 10 / Streets 15)
ARVADA_TRAILS_URL = "https://services1.arcgis.com/eQyVgDz2cjhzbzN7/arcgis/rest/services/Trails/FeatureServer/0/query"
ARVADA_LOCAL_TRAILS_URL = "https://services1.arcgis.com/eQyVgDz2cjhzbzN7/arcgis/rest/services/Trails_Local_and_Connecting/FeatureServer/0/query"
ARVADA_STREETS_URL = "https://services1.arcgis.com/eQyVgDz2cjhzbzN7/arcgis/rest/services/Street_Centerline/FeatureServer/0/query"
ARVADA_STRESS_CACHE = "arvada_bike_stress_data.json"
ARVADA_OFFSTREET_CACHE = "arvada_bike_offstreet_data.json"

# City of Lakewood & Wheat Ridge GIS (City tier: priority 10)
LAKEWOOD_TRAILS_URL = "https://maps.lakewoodco.gov/server/rest/services/PW/Existing_Bike_Facilities_accessible/FeatureServer/0/query"
LAKEWOOD_ONSTREET_URL = "https://maps.lakewoodco.gov/server/rest/services/PW/Existing_Bike_Facilities_accessible/FeatureServer/1/query"
LAKEWOOD_REGIONAL_TRAILS_URL = "https://maps.lakewoodco.gov/server/rest/services/PW/Existing_Bike_Facilities_accessible/FeatureServer/3/query"
WHEAT_RIDGE_TRAILS_URL = "https://services1.arcgis.com/aZEZgA7GEh819dvL/arcgis/rest/services/Parks_and_Rec_Trail_Map_WFL1/FeatureServer/1/query"
LAKEWOOD_STRESS_CACHE = "lakewood_bike_stress_data.json"
LAKEWOOD_OFFSTREET_CACHE = "lakewood_bike_offstreet_data.json"

# Town of Erie GIS (City tier: priority 10 / Streets 15)
ERIE_TRAILS_URL = "https://eags.erieco.gov/arcgis/rest/services/OpenData/FeatureServer/23/query"
ERIE_STREETS_URL = "https://eags.erieco.gov/arcgis/rest/services/OpenData/FeatureServer/4/query"
ERIE_STRESS_CACHE = "erie_bike_stress_data.json"
ERIE_OFFSTREET_CACHE = "erie_bike_offstreet_data.json"

# Jefferson County GIS (County tier: priority 20 / Streets 25)
JEFFCO_BIKE_NETWORK_URL = "https://gisportal.jeffco.us/server/rest/services/BikeNetworkCountywide2018/MapServer/0/query"
JEFFCO_OPEN_SPACE_TRAILS_URL = "https://gisportal.jeffco.us/server/rest/services/Open_Space_Trails/FeatureServer/0/query"
JEFFCO_STREET_CLASS_BASE_URL = "https://gisportal.jeffco.us/server2/rest/services/Street_Classification/MapServer"
JEFFCO_STRESS_CACHE = "jeffco_bike_stress_data.json"
JEFFCO_OFFSTREET_CACHE = "jeffco_bike_offstreet_data.json"

# Adams County GIS (County tier: priority 20 / Streets 25)
ADAMS_COUNTY_TRAILS_URL = "https://services3.arcgis.com/4PNQOtAivErR7nbT/arcgis/rest/services/Trails/FeatureServer/0/query"
ADAMS_COUNTY_ROADS_URL = "https://services3.arcgis.com/4PNQOtAivErR7nbT/arcgis/rest/services/Roads/FeatureServer/0/query"
ADAMS_COUNTY_STRESS_CACHE = "adams_county_bike_stress_data.json"
ADAMS_COUNTY_OFFSTREET_CACHE = "adams_county_bike_offstreet_data.json"

# City of Littleton GIS (City tier: priority 10 / Streets 15)
LITTLETON_TRAILS_URL = "https://services6.arcgis.com/lJUBf9F1fZJRB4zT/arcgis/rest/services/Trails_and_Paths/FeatureServer/178/query"
LITTLETON_STREETS_URL = "https://services6.arcgis.com/lJUBf9F1fZJRB4zT/arcgis/rest/services/StreetCenterline/FeatureServer/1/query"
LITTLETON_STRESS_CACHE = "littleton_bike_stress_data.json"
LITTLETON_OFFSTREET_CACHE = "littleton_bike_offstreet_data.json"

# City of Englewood GIS (City tier: priority 10 / Streets 15)
ENGLEWOOD_BIKE_ROUTES_URL = "https://agiso.englewoodco.gov/public/rest/services/Parks/BikeRoutes/MapServer/0/query"
ENGLEWOOD_TRAILS_URL = "https://agiso.englewoodco.gov/public/rest/services/Parks/Trails/MapServer/0/query"
ENGLEWOOD_ROADS_URL = "https://agiso.englewoodco.gov/arcgis/rest/services/Englewood_Base_Map/FeatureServer/0/query"
ENGLEWOOD_STRESS_CACHE = "englewood_bike_stress_data.json"
ENGLEWOOD_OFFSTREET_CACHE = "englewood_bike_offstreet_data.json"

# City of Sheridan GIS (City tier: priority 10)
SHERIDAN_BIKE_FACILITIES_URL = "https://services8.arcgis.com/l2tzdU7MS2RitdZd/arcgis/rest/services/Bicycle_Facilities/FeatureServer/0/query"
SHERIDAN_STRESS_CACHE = "sheridan_bike_stress_data.json"
SHERIDAN_OFFSTREET_CACHE = "sheridan_bike_offstreet_data.json"

# City of Greenwood Village GIS (City tier: priority 10)
GREENWOOD_VILLAGE_TRAILS_URL = "https://online.greenwoodvillage.com/server/rest/services/City/GreenwoodVillage_GeneralMapViewer_Web_New/MapServer/6/query"
GREENWOOD_VILLAGE_PLAYGROUNDS_URL = "https://online.greenwoodvillage.com/server/rest/services/City/Website_Public/MapServer/11/query"
GREENWOOD_VILLAGE_STRESS_CACHE = "greenwood_village_bike_stress_data.json"
GREENWOOD_VILLAGE_OFFSTREET_CACHE = "greenwood_village_bike_offstreet_data.json"
GREENWOOD_VILLAGE_PLAYGROUNDS_CACHE = "greenwood_village_playground_data.json"

# City of Centennial GIS (City tier: priority 10 / Streets 15)
CENTENNIAL_TRAILS_URL = "https://services2.arcgis.com/qzGaVFGfQxn25AYB/arcgis/rest/services/COC_Trails_BikePaths_Update/FeatureServer/0/query"
CENTENNIAL_STREETS_URL = "https://maps.centennialco.gov/arcgis/rest/services/Centennial_Streets_Public_Facing/FeatureServer/1/query"
CENTENNIAL_STRESS_CACHE = "centennial_bike_stress_data.json"
CENTENNIAL_OFFSTREET_CACHE = "centennial_bike_offstreet_data.json"

# South Suburban Parks & Recreation District (City tier: priority 10)
SSPRD_MAJOR_TRAILS_URL = "https://services3.arcgis.com/ZFmKUKfLNHslSqEG/arcgis/rest/services/Trails/FeatureServer/0/query"
SSPRD_TRAILS_INVENTORY_URL = "https://services3.arcgis.com/ZFmKUKfLNHslSqEG/arcgis/rest/services/Trails_Inventory/FeatureServer/0/query"
SSPRD_PLAYGROUNDS_URL = "https://services3.arcgis.com/ZFmKUKfLNHslSqEG/arcgis/rest/services/Playgrounds/FeatureServer/0/query"
SSPRD_PARKS_URL = "https://services3.arcgis.com/ZFmKUKfLNHslSqEG/arcgis/rest/services/SSPRD_Parks/FeatureServer/0/query"
SSPRD_OFFSTREET_CACHE = "ssprd_bike_offstreet_data.json"
SSPRD_PLAYGROUNDS_CACHE = "ssprd_playground_data.json"

# Arapahoe County GIS (County tier: Streets priority 25)
ARAPAHOE_COUNTY_STREETS_URL = "https://gis.arapahoegov.com/arcgis/rest/services/OpenDataService/FeatureServer/1/query"
ARAPAHOE_COUNTY_STRESS_CACHE = "arapahoe_county_bike_stress_data.json"

# Douglas County GIS (County tier: priority 20)
DOUGLAS_COUNTY_TRAILS_URL = "https://services.arcgis.com/seTexOicoRXDvRsJ/arcgis/rest/services/Douglas_County_Trails_Miles/FeatureServer/0/query"
DOUGLAS_COUNTY_PLAYGROUNDS_URL = "https://services.arcgis.com/seTexOicoRXDvRsJ/arcgis/rest/services/Playground_Locations_view/FeatureServer/21/query"
DOUGLAS_COUNTY_OFFSTREET_CACHE = "douglas_county_bike_offstreet_data.json"
DOUGLAS_COUNTY_PLAYGROUNDS_CACHE = "douglas_county_playground_data.json"

# Adams County additional Bike Routes & Parks/Playgrounds
ADAMS_COUNTY_BIKE_ROUTES_URL = "https://services3.arcgis.com/4PNQOtAivErR7nbT/arcgis/rest/services/Adams_County_Bike_Routes/FeatureServer/0/query"
ADAMS_COUNTY_PARKS_URL = "https://services3.arcgis.com/4PNQOtAivErR7nbT/arcgis/rest/services/Parks/FeatureServer/0/query"
ADAMS_COUNTY_PLAYGROUNDS_CACHE = "adams_county_playground_data.json"

# City of Aurora GIS (City tier: priority 10 / Streets 15)
AURORA_BIKE_LANES_URL = "https://ags.auroragov.org/aurora/rest/services/OpenData2/MapServer/178/query"
AURORA_SHARROWS_URL = "https://ags.auroragov.org/aurora/rest/services/OpenData2/MapServer/179/query"
AURORA_BIKE_ROUTES_URL = "https://ags.auroragov.org/aurora/rest/services/OpenData2/MapServer/180/query"
AURORA_STREETS_URL = "https://ags.auroragov.org/aurora/rest/services/OpenData/MapServer/15/query"
AURORA_TRAILS_URL = "https://services3.arcgis.com/0Va1ID99NSrNyyPX/arcgis/rest/services/Trails_All_Existing_Public_View_Layer/FeatureServer/48/query"
AURORA_PLAYGROUNDS_URL = "https://services3.arcgis.com/0Va1ID99NSrNyyPX/arcgis/rest/services/PROS_Playground_Asset_View_Layer/FeatureServer/1/query"
AURORA_STRESS_CACHE = "aurora_bike_stress_data.json"
AURORA_OFFSTREET_CACHE = "aurora_bike_offstreet_data.json"
AURORA_PLAYGROUNDS_CACHE = "aurora_playground_data.json"

# City of Thornton GIS (City tier: priority 10)
THORNTON_TRAILS_URL = "https://services6.arcgis.com/bom7L4u7y1k0qkF1/arcgis/rest/services/Thornton_Trails/FeatureServer/0/query"
THORNTON_STRESS_CACHE = "thornton_bike_stress_data.json"
THORNTON_OFFSTREET_CACHE = "thornton_bike_offstreet_data.json"

# City of Northglenn GIS (City tier: priority 10)
NORTHGLENN_PARK_ASSETS_URL = "https://services7.arcgis.com/JeS0Sns8Qnvm0GB9/arcgis/rest/services/Park_Assets_View/FeatureServer/0/query"
NORTHGLENN_PLAYGROUNDS_CACHE = "northglenn_playground_data.json"

# Commerce City GIS (City tier: priority 10)
COMMERCE_CITY_PARK_ASSETS_URL = "https://services.arcgis.com/iyZLRarIZZa0GHya/arcgis/rest/services/Park_Asset_Area/FeatureServer/0/query"
COMMERCE_CITY_PLAYGROUNDS_CACHE = "commerce_city_playground_data.json"

# City of Brighton GIS (City tier: priority 10 / Streets 15)
BRIGHTON_TRAILS_URL = "https://maps.brightonco.gov/public/rest/services/Dept_Parks_Rec/Public_Trails/MapServer/0/query"
BRIGHTON_STREETS_URL = "https://maps.brightonco.gov/public/rest/services/Dept_PW/BrightonStreets_FeatureLayer/FeatureServer/0/query"
BRIGHTON_STRESS_CACHE = "brighton_bike_stress_data.json"
BRIGHTON_OFFSTREET_CACHE = "brighton_bike_offstreet_data.json"

# City of Longmont GIS (City tier: priority 10 / HIN 12 / Streets 15)
LONGMONT_BICYCLE_URL = "https://services1.arcgis.com/Sb0rgSd67ecLKIvl/arcgis/rest/services/FINAL_Bicycle_WFL1/FeatureServer/0/query"
LONGMONT_GREENWAY_URL = "https://services1.arcgis.com/Sb0rgSd67ecLKIvl/arcgis/rest/services/PrimaryGreenway/FeatureServer/0/query"
LONGMONT_HIN_URL = "https://pwnrmaps.ci.longmont.co.us/arcgis_public/rest/services/STREET/HIN_HRN_Longmont/FeatureServer/2/query"
LONGMONT_ROADS_URL = "https://pwnrmaps.ci.longmont.co.us/arcgis_public/rest/services/STREET/Longmont_Roads_Alleys/FeatureServer/0/query"
LONGMONT_STRESS_CACHE = "longmont_bike_stress_data.json"
LONGMONT_OFFSTREET_CACHE = "longmont_bike_offstreet_data.json"

# Town of Lyons GIS (City tier: priority 10)
LYONS_TRAILS_URL = "https://services1.arcgis.com/upSnbuH7dAfu37yT/arcgis/rest/services/ParksRecreation_PublicView/FeatureServer/1/query"
LYONS_OFFSTREET_CACHE = "lyons_bike_offstreet_data.json"

# Town of Berthoud GIS (City tier: priority 10 / Streets 15)
BERTHOUD_TRAILS_URL = "https://services1.arcgis.com/T41fJTDton7figwh/arcgis/rest/services/Existing_Trails_view/FeatureServer/4/query"
BERTHOUD_ROADS_URL = "https://services1.arcgis.com/T41fJTDton7figwh/arcgis/rest/services/Berthoud_Road_Classifications/FeatureServer/38/query"
BERTHOUD_STRESS_CACHE = "berthoud_bike_stress_data.json"
BERTHOUD_OFFSTREET_CACHE = "berthoud_bike_offstreet_data.json"

# City of Loveland GIS (City tier: priority 10 / Streets 15)
LOVELAND_RECTRAIL_URL = "https://mapserv.cityofloveland.org/arcgis/rest/services/layers/RecTrail/MapServer/0/query"
LOVELAND_PARK_TRAILS_URL = "https://mapserv.cityofloveland.org/arcgis/rest/services/layers/NaturalAreaParkTrails/MapServer/0/query"
LOVELAND_BIKE_LANES_URL = "https://services1.arcgis.com/d4MV7N9xmuHYbLrF/arcgis/rest/services/Bike_Lanes/FeatureServer/0/query"
LOVELAND_BIKE_ROUTES_URL = "https://services1.arcgis.com/d4MV7N9xmuHYbLrF/arcgis/rest/services/Bike_Routes/FeatureServer/0/query"
LOVELAND_ROADS_URL = "https://mapserv.cityofloveland.org/arcgis/rest/services/layers/RoadCenterline/MapServer/0/query"
LOVELAND_STRESS_CACHE = "loveland_bike_stress_data.json"
LOVELAND_OFFSTREET_CACHE = "loveland_bike_offstreet_data.json"

# Larimer County GIS (County tier: Streets priority 25)
LARIMER_COUNTY_ROADS_URL = "https://services.arcgis.com/4Y5FNypV9g2Wgf92/arcgis/rest/services/LC_LETA_Road_CL/FeatureServer/0/query"
LARIMER_COUNTY_STRESS_CACHE = "larimer_county_bike_stress_data.json"

# Weld County GIS (County tier: Streets priority 25)
WELD_COUNTY_ROADS_URL = "https://services.arcgis.com/ewjSqmSyHJnkfBLL/arcgis/rest/services/Highway_Users_Tax_Fund_Roads_open_data/FeatureServer/9/query"
WELD_COUNTY_STRESS_CACHE = "weld_county_bike_stress_data.json"

BROOMFIELD_STREET_STRESS_MAP = {
    "local": "Low",
    "connector": "Medium",
    "minor arterial": "High",
    "major arterial": "High",
    "primary arterial": "High",
    "regional arterial": "High",
    "freeway": "High",
}


def request_json(url, params=None):
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"User-Agent": "BoulderCasualBikeRouter/1.0"})
    with urllib.request.urlopen(request, timeout=90) as response:
        return json.loads(response.read().decode("utf-8"))


def atomic_json_write(path, data):
    directory = os.path.dirname(path)
    with tempfile.NamedTemporaryFile("w", dir=directory, delete=False, suffix=".tmp") as handle:
        json.dump(data, handle, separators=(",", ":"))
        temp_path = handle.name
    os.replace(temp_path, path)
    os.chmod(path, 0o644)


def iter_line_coordinates(geometry):
    if geometry.get("type") == "LineString":
        yield geometry.get("coordinates", [])
    elif geometry.get("type") == "MultiLineString":
        yield from geometry.get("coordinates", [])


def _round_coord_pair(pt, precision=6):
    return [round(float(pt[0]), precision), round(float(pt[1]), precision)]


def round_geometry_coords(geometry, precision=6):
    """Round coordinate pairs to ~0.1m precision to keep GIS caches lean."""
    if not geometry:
        return geometry
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if gtype == "Point" and isinstance(coords, list) and len(coords) >= 2:
        return {"type": "Point", "coordinates": _round_coord_pair(coords, precision)}
    if gtype == "LineString" and isinstance(coords, list):
        return {
            "type": "LineString",
            "coordinates": [_round_coord_pair(pt, precision) for pt in coords if len(pt) >= 2],
        }
    if gtype == "MultiLineString" and isinstance(coords, list):
        return {
            "type": "MultiLineString",
            "coordinates": [
                [_round_coord_pair(pt, precision) for pt in line if len(pt) >= 2]
                for line in coords
            ],
        }
    if gtype == "Polygon" and isinstance(coords, list):
        return {
            "type": "Polygon",
            "coordinates": [
                [_round_coord_pair(pt, precision) for pt in ring if len(pt) >= 2]
                for ring in coords
            ],
        }
    if gtype == "MultiPolygon" and isinstance(coords, list):
        return {
            "type": "MultiPolygon",
            "coordinates": [
                [
                    [_round_coord_pair(pt, precision) for pt in ring if len(pt) >= 2]
                    for ring in polygon
                ]
                for polygon in coords
            ],
        }
    return geometry


BOULDER_KEEP_PROPERTIES = {
    "boulder_bike_stress_data.json": (
        "BIKESTRESS",
        "FACILITYTYPE",
        "STREETNAME",
        "NAME",
        "SOURCE_PRIORITY",
        "SOURCE_REGION",
    ),
    "boulder_bike_offstreet_data.json": (
        "FACILITYTYPE",
        "NAME",
        "STREETNAME",
        "BICYCLES",
        "EBIKE",
        "COMFORT_CLASS",
        "SOURCE_PRIORITY",
        "SOURCE_REGION",
    ),
    "boulder_playground_data.json": (
        "OBJECTID",
        "GLOBALID",
        "PROPNAME",
        "NAME",
        "PLAYTYPE",
        "SOURCE_REGION",
    ),
}


def slim_boulder_dataset(filename, data, precision=6):
    """Strip unused ArcGIS metadata and round coordinates on City of Boulder GeoJSON."""
    keep_keys = BOULDER_KEEP_PROPERTIES.get(os.path.basename(filename))
    if not keep_keys or not isinstance(data, dict):
        return data
    slim_features = []
    for feature in data.get("features", []):
        props = feature.get("properties") or {}
        slim_props = {key: props[key] for key in keep_keys if key in props and props[key] is not None}
        if "SOURCE_REGION" not in slim_props:
            slim_props["SOURCE_REGION"] = "boulder"
        if "SOURCE_PRIORITY" in keep_keys and "SOURCE_PRIORITY" not in slim_props:
            slim_props["SOURCE_PRIORITY"] = SOURCE_PRIORITY_CITY
        slim_features.append({
            "type": "Feature",
            "geometry": round_geometry_coords(feature.get("geometry"), precision=precision),
            "properties": slim_props,
        })
    result = {"type": "FeatureCollection", "features": slim_features}
    if isinstance(data.get("metadata"), dict):
        result["metadata"] = data["metadata"]
    return result


def validate_line_collection(features, label="GIS dataset"):
    if not features:
        raise ValueError(f"{label} returned no eligible line features")
    bounds = [180.0, 90.0, -180.0, -90.0]
    coordinate_count = 0
    for feature in features:
        for line in iter_line_coordinates(feature["geometry"]):
            for coordinate in line:
                if len(coordinate) < 2:
                    raise ValueError(f"{label} geometry contains an invalid coordinate")
                lon, lat = coordinate[:2]
                if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                    raise ValueError(f"{label} geometry is not WGS84")
                bounds = [min(bounds[0], lon), min(bounds[1], lat), max(bounds[2], lon), max(bounds[3], lat)]
                coordinate_count += 1
    if coordinate_count == 0:
        raise ValueError(f"{label} contains no line coordinates")
    return bounds


def validate_point_collection(features, label="GIS point dataset"):
    if not features:
        raise ValueError(f"{label} returned no eligible point features")
    bounds = [180.0, 90.0, -180.0, -90.0]
    point_count = 0
    for feature in features:
        geometry = (feature or {}).get("geometry") or {}
        if geometry.get("type") != "Point":
            raise ValueError(f"{label} contains non-Point geometry: {geometry.get('type')}")
        coords = geometry.get("coordinates")
        if not isinstance(coords, list) or len(coords) < 2:
            raise ValueError(f"{label} geometry contains an invalid point coordinate")
        lon, lat = float(coords[0]), float(coords[1])
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError(f"{label} geometry is not WGS84")
        bounds = [min(bounds[0], lon), min(bounds[1], lat), max(bounds[2], lon), max(bounds[3], lat)]
        point_count += 1
    if point_count == 0:
        raise ValueError(f"{label} contains no point coordinates")
    return bounds


def fetch_arcgis_geojson_pages(
    url,
    where="1=1",
    out_fields="*",
    order_by="OBJECTID",
    bbox=None,
    page_size=ARCGIS_PAGE_SIZE,
    geometry_precision=None,
):
    features = []
    offset = 0
    base_params = {
        "where": where,
        "outFields": out_fields,
        "returnGeometry": "true",
        "outSR": 4326,
        "f": "geojson",
        "orderByFields": order_by,
        "resultRecordCount": page_size,
    }
    if geometry_precision is not None:
        base_params["geometryPrecision"] = int(geometry_precision)
    if bbox is not None:
        base_params.update({
            "geometry": ",".join(str(v) for v in bbox),
            "geometryType": "esriGeometryEnvelope",
            "inSR": 4326,
            "spatialRel": "esriSpatialRelIntersects",
        })
    while True:
        params = dict(base_params, resultOffset=offset)
        page = request_json(url, params)
        if not isinstance(page, dict):
            raise RuntimeError(f"Unexpected ArcGIS response type at {url}: {type(page).__name__}")
        if "error" in page:
            raise RuntimeError(f"ArcGIS query error at {url}: {page['error']}")
        page_features = page.get("features")
        if not isinstance(page_features, list):
            raise RuntimeError(f"ArcGIS response missing features list at {url}")
        features.extend(page_features)
        if not page_features:
            break
        exceeded = bool(
            (page.get("properties") or {}).get("exceededTransferLimit")
            or page.get("exceededTransferLimit")
        )
        if not exceeded and len(page_features) < page_size:
            break
        offset += len(page_features)
    return features


# --- Broomfield Normalizers (City GIS: priority 10) ---

_BROOMFIELD_GENERIC_NAMES = {
    "",
    "none",
    "null",
    "n/a",
    "unknown",
    "field",
    "new",
    "bikeway",
    "bikeway eastbound",
    "bikeway westbound",
    "bikeway northbound",
    "bikeway southbound",
    "neighborhood trail connection",
}

_TRAIL_NAME_ACRONYMS = {"us": "US", "sh": "SH", "co": "CO", "lobo": "LoBo", "nw": "NW", "ne": "NE", "sw": "SW", "se": "SE"}


def _title_case_trail_name(raw_name):
    text = re.sub(r"\s+", " ", str(raw_name or "").strip())
    if not text:
        return ""
    if text != text.upper():
        return text
    words = []
    for tok in text.split(" "):
        low = tok.lower()
        if low in _TRAIL_NAME_ACRONYMS:
            words.append(_TRAIL_NAME_ACRONYMS[low])
        elif "-" in tok:
            parts = [
                _TRAIL_NAME_ACRONYMS.get(p.lower(), p.capitalize())
                for p in tok.split("-")
            ]
            words.append("-".join(parts))
        else:
            words.append(tok.capitalize())
    return " ".join(words)


def _extract_broomfield_trail_name(properties):
    """Extract the best human-readable trail name from Broomfield Trails ArcGIS attributes."""
    candidates = [
        properties.get("SITE_NAME"),
        properties.get("ALTERNATE_NAME"),
        properties.get("USER_COMMENT"),
    ]
    historic = str(properties.get("HISTORIC_VALUES") or "")
    match = re.search(r"System Name:\s*([^,]+)", historic)
    if match:
        candidates.append(match.group(1))

    fallback_generic = None
    for raw in candidates:
        cleaned = re.sub(r"\s+", " ", str(raw or "").strip())
        if not cleaned:
            continue
        low = cleaned.lower()
        if low in _BROOMFIELD_GENERIC_NAMES:
            if low == "neighborhood trail connection" and fallback_generic is None:
                fallback_generic = "Neighborhood Trail"
            continue
        return _title_case_trail_name(cleaned)
    return fallback_generic or "Unnamed Broomfield Trail"


def normalize_broomfield_trail(feature):
    properties = feature.get("properties") or {}
    status = str(properties.get("STATUS") or "").strip().upper()
    bike_allowed = str(properties.get("BAT_BIKE") or "").strip().lower()
    geometry = feature.get("geometry") or {}
    if status != "EXISTING" or bike_allowed not in {"yes", "y", "true", "1"}:
        return None
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    trail_type = str(properties.get("TRAIL_TYPE") or properties.get("BAT_TRAILTYPE") or "").strip()
    bat_trail_type = str(properties.get("BAT_TRAILTYPE") or "").strip()
    surface_type = str(properties.get("BAT_SURTYPE") or "").strip()
    facility_types = {
        "multi-use path": "Multi-Use Path",
        "soft surface trail": "Soft Surface Trail",
        "on-street bike lane": "On-Street Bike Lane",
        "detached sidewalk": "Sidewalk",
        "attached sidewalk": "Sidewalk",
        "8ft attached sidewalk": "Sidewalk",
        "cross-walk": "Pedestrian Path",
    }
    facility_type = facility_types.get(trail_type.lower())
    if facility_type is None:
        return None
    normalized = {
        "FACILITYTYPE": facility_type,
        "BICYCLES": "Yes",
        "EBIKE": "Yes",
        "NAME": _extract_broomfield_trail_name(properties),
        "SOURCE_REGION": "broomfield",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_TRAIL_TYPE": trail_type,
        "SOURCE_BAT_TRAILTYPE": bat_trail_type,
        "SOURCE_SURFACE_TYPE": surface_type,
        "COMFORT_CLASS": "soft_surface" if "soft" in surface_type.lower() else "hard_surface",
    }
    raw_width = properties.get("WIDTH")
    if isinstance(raw_width, (int, float)) and raw_width > 0:
        normalized["WIDTH_FT"] = int(round(raw_width))
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": normalized,
    }


def normalize_broomfield_street_stress(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    func_class = str(properties.get("FUNCTIONAL_CLASS") or "").strip()
    stress = BROOMFIELD_STREET_STRESS_MAP.get(func_class.lower())
    if not stress:
        return None
    street_name = (properties.get("FULL_STREETNAME") or properties.get("STREET_NAME") or "Unnamed Street").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": street_name,
            "SOURCE_REGION": "broomfield",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Streets",
            "SOURCE_CLASS": func_class,
        },
    }


def normalize_broomfield_bike_lane(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("Trail_Status") or "").strip().lower()
    if status != "existing lane":
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": "None",
            "FACILITYTYPE": "On-Street Bike Lane",
            "STREETNAME": "Broomfield Bike Lane",
            "SOURCE_REGION": "broomfield",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Bike_Lanes",
            "SOURCE_CLASS": properties.get("Trail_Type") or "On-street Bike Lane",
        },
    }


def normalize_broomfield_low_stress_onstreet(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    corridor_type = str(properties.get("Type") or "").strip().lower()
    if corridor_type != "on-street bike":
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": "Low",
            "FACILITYTYPE": "Designated Bike Route",
            "STREETNAME": "Broomfield Low-Stress Bikeway",
            "SOURCE_REGION": "broomfield",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Low_Stress_Network",
            "SOURCE_CLASS": properties.get("Type") or "On-Street Bike",
        },
    }


def normalize_broomfield_park_playground(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") != "Point":
        return None
    amenities = str(properties.get("AMENITIES") or "").lower()
    if "playground" not in amenities:
        return None
    place_name = str(properties.get("PLACE_NAME") or "").strip()
    if not place_name:
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "OBJECTID": properties.get("OBJECTID") or properties.get("GIS_ID"),
            "PROPNAME": place_name,
            "NAME": f"{place_name} Playground",
            "PLAYTYPE": "Park Playground",
            "SITE_TYPE": properties.get("SITE_TYPE") or "Park",
            "ADDRESS": properties.get("ADDRESS") or "",
            "SOURCE_REGION": "broomfield",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "OpenspaceParksTrails",
        },
    }


# --- Boulder County Normalizers (County BLTS / BikeLinks / Trails: priority 20) ---

def classify_boulder_county_blts(feature_type_code, speed_limit):
    """Map Boulder County street CFCC + speed limit to canonical Low/Medium/High stress."""
    code = str(feature_type_code or "").strip().upper()
    try:
        speed = int(speed_limit) if speed_limit is not None else 0
    except (TypeError, ValueError):
        speed = 0

    if code in {"A10", "A11", "A15", "A20", "A21", "A25"} or speed >= 40:
        return "High"
    if code in {"A30", "A31", "A34", "A35"} or 30 <= speed < 40:
        return "Medium"
    if code in {"A40", "A41", "A45"}:
        return "Low"
    return None


def normalize_boulder_county_street_blts(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    code = str(properties.get("FEATURETYPECODE") or "").strip().upper()
    speed = properties.get("SPEEDLIMIT")
    stress = classify_boulder_county_blts(code, speed)
    if not stress:
        return None
    street_name = (properties.get("LABELNAME") or properties.get("STREETNAME") or "Unnamed Road").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": street_name,
            "SPEEDLIMIT": speed,
            "SOURCE_REGION": "boulder_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "STREETS_BLTS",
            "SOURCE_CLASS": code,
        },
    }


def normalize_boulder_county_bikelinks(feature):
    """Normalize Boulder County BikeLinksWeb/MapServer/1 into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None

    cls = properties.get("BIKELINKSCLASS")
    location = str(properties.get("LOCATION") or "Boulder County").strip()
    geom = round_geometry_coords(geometry)

    # Off-street paths
    if cls == 3:  # Multi-Use Path (paved)
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": f"{location} Multi-Use Path",
                "SOURCE_REGION": "boulder_county",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
                "SOURCE_LAYER": "BikeLinksWeb",
                "COMFORT_CLASS": "hard_surface",
            },
        }
    if cls == 1:  # Multi-Use Path (soft surface)
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Soft Surface Trail",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": f"{location} Soft Surface Trail",
                "SOURCE_REGION": "boulder_county",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
                "SOURCE_LAYER": "BikeLinksWeb",
                "COMFORT_CLASS": "soft_surface",
            },
        }

    # On-street facilities
    onstreet_map = {
        2: ("None", "On-Street Bike Lane"),
        6: ("None", "On-Street Bike Lane"),
        7: ("None", "Contra Flow Bike Lane"),
        4: ("Low", "Designated Bike Route"),
        5: ("None", "Bikeable Shoulder"),
    }
    mapped = onstreet_map.get(cls)
    if not mapped:
        return None, None

    stress, facility_type = mapped
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geom,
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": facility_type,
            "STREETNAME": f"{location} {facility_type}",
            "SOURCE_REGION": "boulder_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "BikeLinksWeb",
            "SOURCE_CLASS": str(cls),
        },
    }, None


def normalize_boulder_county_trail(feature, source_layer):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    # Filter closed or no-bike trails
    seg_status = str(properties.get("SegmentStatus") or properties.get("ASSETSTATUS") or "Open").strip().lower()
    if seg_status in {"closed", "retired", "planned", "proposed"}:
        return None
    bikes = str(properties.get("BIKES") or "Yes").strip().lower()
    if bikes in {"no", "n", "false", "0"}:
        return None

    ebike_raw = str(properties.get("ELECTRICBIKE") or "Yes").strip().lower()
    ebike = "No" if ebike_raw in {"no", "n", "false", "0"} else "Yes"

    raw_type = str(
        properties.get("MULTIMODAL_TRAIL_TYPE")
        or properties.get("TRAIL_CATEGORY")
        or properties.get("TRAILTYPE")
        or ""
    ).strip().lower()
    surface = str(
        properties.get("SURFACETYPE")
        or properties.get("PAVETYPE")
        or properties.get("SURFACEMATERIAL")
        or ""
    ).strip().lower()

    soft_surface_keywords = (
        "crusher",
        "natural",
        "dirt",
        "gravel",
        "road base",
        "aggregate",
        "wood",
        "unpaved",
        "soil",
        "native",
    )
    if "sidewalk" in raw_type:
        facility_type = "Sidewalk"
        comfort = "hard_surface"
    elif any(k in surface for k in soft_surface_keywords):
        facility_type = "Soft Surface Trail"
        comfort = "soft_surface"
    elif any(k in surface for k in ("concrete", "asphalt", "paved")) or "multi-use" in raw_type or "bikeway" in raw_type:
        facility_type = "Multi-Use Path"
        comfort = "hard_surface"
    else:
        facility_type = "Soft Surface Trail"
        comfort = "soft_surface"

    name = (
        properties.get("TRAILNAME")
        or properties.get("FEAT_NAME")
        or properties.get("TRAIL_SYSTEM")
        or "Boulder County Trail"
    )
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": facility_type,
            "BICYCLES": "Yes",
            "EBIKE": ebike,
            "NAME": str(name).strip(),
            "SOURCE_REGION": "boulder_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": source_layer,
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": comfort,
        },
    }


# --- DRCOG Regional Normalizers (Regional tier: priority 30) ---

def normalize_drcog_facility(feature):
    """Normalize DRCOG bicycle_facility_inventory into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None


    status = str(properties.get("status") or "").strip().upper()
    if status != "EXISTING":
        return None, None


    fac_type = str(properties.get("fac_type") or "").strip().upper()
    surface = str(properties.get("surface") or "").strip().upper()
    name = str(properties.get("name") or properties.get("alt_name") or "DRCOG Bikeway").strip()
    geom = round_geometry_coords(geometry)

    # On-street facilities
    if fac_type == "SEPARATED BICYCLE LANE":
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Protected Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
            },
        }, None
    if fac_type in {"BICYCLE LANE", "BUFFERED BICYCLE LANE"}:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "On-Street Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
            },
        }, None
    if fac_type in {"BIKE BOULEVARD", "NEIGHBORHOOD BIKEWAY", "SIGNED ROUTE", "SHARED ROADWAY"}:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Designated Bike Route",
                "STREETNAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
            },
        }, None
    if "SHOULDER" in fac_type:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "Bikeable Shoulder",
                "STREETNAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
            },
        }, None

    # Off-street paths
    if fac_type in {"SHARED USE PATH", "SIDEPATH", "LOCAL PATH", "UNPAVED PATH"}:
        is_unpaved = fac_type == "UNPAVED PATH" or surface == "UNPAVED"
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Soft Surface Trail" if is_unpaved else "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "drcog",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
                "SOURCE_LAYER": "DRCOG_BFI",
                "SOURCE_CLASS": fac_type,
                "SOURCE_SURFACE_TYPE": surface,
                "COMFORT_CLASS": "soft_surface" if is_unpaved else "hard_surface",
            },
        }
    return None, None


# --- COTREX Trails Normalizer (CPW Regional tier: priority 30) ---

def normalize_cotrex_trail(feature):
    """Normalize a CPW COTREX trail feature into our canonical offstreet GeoJSON schema."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    bike_raw = str(properties.get("bike") or "").strip().lower()
    if bike_raw in {"no", "n", "false", "0", "prohibited", "closed"}:
        bicycles_allowed = "No"
    else:
        bicycles_allowed = "Yes"

    surface_raw = str(properties.get("surface") or "").strip()
    surface_low = surface_raw.lower()
    if any(tok in surface_low for tok in ("paved", "asphalt", "concrete", "hard", "chip")):
        facility_type = "Multi-Use Path"
        comfort_class = "hard_surface"
    elif any(
        tok in surface_low
        for tok in ("dirt", "gravel", "crushed", "stone", "natural", "soil", "native", "unpaved", "sand", "rock", "grass", "soft")
    ):
        facility_type = "Soft Surface Trail"
        comfort_class = "soft_surface"
    else:
        # Unknown/blank surface on COTREX defaults to Soft Surface Trail (conservative for casual cycling)
        facility_type = "Soft Surface Trail"
        comfort_class = "soft_surface"

    name = (
        str(properties.get("name") or "").strip()
        or str(properties.get("name_1") or "").strip()
        or str(properties.get("name_2") or "").strip()
        or "COTREX Trail"
    )
    manager = str(properties.get("manager") or "").strip()
    plowed = str(properties.get("plowed") or "").strip()
    seasonality = str(properties.get("seasonalit") or properties.get("seasonality") or "").strip()

    normalized_props = {
        "FACILITYTYPE": facility_type,
        "BICYCLES": bicycles_allowed,
        "EBIKE": "No" if bicycles_allowed == "No" else "Yes",
        "NAME": name,
        "SOURCE_REGION": "cotrex",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
        "SOURCE_LAYER": "COTREXTrails",
        "SOURCE_SURFACE_TYPE": surface_raw,
        "COMFORT_CLASS": comfort_class,
    }
    if manager:
        normalized_props["MANAGER"] = manager
    if plowed:
        normalized_props["PLOWED"] = plowed
    if seasonality:
        normalized_props["SEASONALITY"] = seasonality

    return {
        "type": "Feature",
        "id": feature.get("id") or properties.get("FID"),
        "geometry": round_geometry_coords(geometry),
        "properties": normalized_props,
    }


def fetch_cotrex_data(bbox=REGIONAL_QUERY_BBOX):
    raw_features = fetch_arcgis_geojson_pages(
        COTREX_TRAILS_URL,
        where="1=1",
        out_fields="FID,name,name_1,name_2,surface,bike,type,manager,plowed,seasonalit",
        order_by="FID",
        bbox=bbox,
        page_size=ARCGIS_PAGE_SIZE,
    )
    normalized = [item for f in raw_features if (item := normalize_cotrex_trail(f))]
    return _build_collection(
        normalized,
        [COTREX_TRAILS_URL],
        label="COTREX Trails (CPW)",
    )


# --- DRCOG Bike Counts & Active Transportation Corridors ---

def aggregate_drcog_bike_counts(raw_features):
    """Aggregate raw DRCOG count rows by COUNT_LOC_ID into median/mean daily bicycle volume."""
    grouped = {}
    for feat in raw_features:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        count_type = str(props.get("COUNT_TYPE") or "").strip().lower()
        if count_type and "bike" not in count_type and "bicycl" not in count_type:
            continue
        raw_total = props.get("COUNT_TOTAL")
        if raw_total is None:
            continue
        try:
            total = float(raw_total)
        except (TypeError, ValueError):
            continue
        if total < 0:
            continue

        # Normalize partial-day counts cautiously only when HOURS is valid (prefer >= 8h)
        try:
            hours = float(props.get("HOURS") or 24.0)
        except (TypeError, ValueError):
            hours = 24.0
        if hours <= 0:
            hours = 24.0
        daily_est = total if hours >= 20.0 else total * (24.0 / max(hours, 4.0))

        coords = geom.get("coordinates") if geom.get("type") == "Point" else None
        lon = props.get("LONG")
        lat = props.get("LAT")
        if (lon is None or lat is None) and isinstance(coords, list) and len(coords) >= 2:
            lon, lat = coords[0], coords[1]
        if lon is None or lat is None:
            continue
        try:
            lon_f = round(float(lon), 6)
            lat_f = round(float(lat), 6)
        except (TypeError, ValueError):
            continue

        loc_id = str(props.get("COUNT_LOC_ID") or "").strip() or f"{lat_f:.5f},{lon_f:.5f}"
        entry = grouped.get(loc_id)
        if entry is None:
            entry = {
                "count_loc_id": loc_id,
                "name": str(props.get("NAME") or "DRCOG Count Station").strip(),
                "county": str(props.get("COUNTY") or "").strip(),
                "data_source": str(props.get("DATA_SOURCE") or "").strip(),
                "loc_detail": str(props.get("Loc_Detail") or "").strip(),
                "lat": lat_f,
                "lon": lon_f,
                "daily_values": [],
                "years": [],
            }
            grouped[loc_id] = entry
        entry["daily_values"].append(daily_est)
        year_str = str(props.get("YEAR") or "").strip()
        if year_str.isdigit():
            entry["years"].append(int(year_str))

    features = []
    for loc_id, entry in sorted(grouped.items()):
        vals = sorted(entry["daily_values"])
        n = len(vals)
        mid = n // 2
        median_v = vals[mid] if n % 2 == 1 else (vals[mid - 1] + vals[mid]) / 2.0
        mean_v = sum(vals) / n
        props = {
            "COUNT_LOC_ID": loc_id,
            "NAME": entry["name"],
            "COUNTY": entry["county"],
            "DATA_SOURCE": entry["data_source"],
            "LOC_DETAIL": entry["loc_detail"],
            "MEDIAN_DAILY_BIKES": round(median_v, 1),
            "MEAN_DAILY_BIKES": round(mean_v, 1),
            "SAMPLE_COUNT": n,
            "LATEST_YEAR": max(entry["years"]) if entry["years"] else None,
            "SOURCE_REGION": "drcog",
        }
        features.append({
            "type": "Feature",
            "id": loc_id,
            "geometry": {"type": "Point", "coordinates": [entry["lon"], entry["lat"]]},
            "properties": props,
        })
    return features


def fetch_drcog_bike_counts(bbox=REGIONAL_QUERY_BBOX):
    raw_features = fetch_arcgis_geojson_pages(
        DRCOG_BIKE_COUNTS_URL,
        where="COUNT_TYPE = 'Bicycle'",
        out_fields="OBJECTID,NAME,COUNT_LOC_ID,COUNTY,LONG,LAT,DATA_SOURCE,HOURS,YEAR,COUNT_TOTAL,COUNT_TYPE,Loc_Detail",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=ARCGIS_PAGE_SIZE,
    )
    aggregated = aggregate_drcog_bike_counts(raw_features)
    return _build_collection(
        aggregated,
        [DRCOG_BIKE_COUNTS_URL],
        label="DRCOG Bicycle Counts",
        validate_lines=False,
    )


def normalize_drcog_active_corridor(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    name = str(properties.get("name") or properties.get("alt_name") or "DRCOG Active Corridor").strip()
    if not name:
        name = "DRCOG Active Corridor"
    return {
        "type": "Feature",
        "id": feature.get("id") or properties.get("objectid"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "NAME": name,
            "FAC_TYPE": str(properties.get("fac_type") or "").strip(),
            "STATUS": str(properties.get("status") or "").strip(),
            "SURFACE": str(properties.get("surface") or "").strip(),
            "ATC": str(properties.get("atc") or "YES").strip(),
            "ON_OFF": str(properties.get("on_off") or "").strip(),
            "SOURCE_REGION": "drcog",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL,
            "SOURCE_LAYER": "DRCOG_ATC",
        },
    }


def fetch_drcog_active_corridors(bbox=REGIONAL_QUERY_BBOX):
    raw_features = fetch_arcgis_geojson_pages(
        DRCOG_ACTIVE_CORRIDORS_URL,
        where="1=1",
        out_fields="objectid,fac_type,status,name,alt_name,surface,atc,on_off",
        order_by="objectid",
        bbox=bbox,
        page_size=ARCGIS_PAGE_SIZE,
    )
    normalized = [item for f in raw_features if (item := normalize_drcog_active_corridor(f))]
    return _build_collection(
        normalized,
        [DRCOG_ACTIVE_CORRIDORS_URL],
        label="DRCOG Active Transportation Corridors",
    )


def _ring_signed_area(pts):
    if len(pts) < 3:
        return 0.0
    area2 = 0.0
    n = len(pts)
    for i in range(n):
        x0, y0 = float(pts[i][0]), float(pts[i][1])
        x1, y1 = float(pts[(i + 1) % n][0]), float(pts[(i + 1) % n][1])
        area2 += x0 * y1 - x1 * y0
    return area2 * 0.5


def _point_in_ring(x, y, pts):
    inside = False
    n = len(pts)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = float(pts[i][0]), float(pts[i][1])
        xj, yj = float(pts[j][0]), float(pts[j][1])
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _polygon_interior_point(pts):
    """Return a point guaranteed inside a simple polygon ring (pure Python)."""
    n = len(pts)
    if n < 3:
        lon = sum(float(p[0]) for p in pts) / n
        lat = sum(float(p[1]) for p in pts) / n
        return lon, lat
    # Area-weighted centroid first
    area2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(n):
        x0, y0 = float(pts[i][0]), float(pts[i][1])
        x1, y1 = float(pts[(i + 1) % n][0]), float(pts[(i + 1) % n][1])
        cross = x0 * y1 - x1 * y0
        area2 += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    if abs(area2) > 1e-18:
        cx /= 3.0 * area2
        cy /= 3.0 * area2
        if _point_in_ring(cx, cy, pts):
            return cx, cy
    # Concave polygon: find midpoint of widest interior scanline span
    ys = sorted({float(p[1]) for p in pts})
    candidate_ys = [(ys[i] + ys[i + 1]) * 0.5 for i in range(len(ys) - 1)]
    if abs(area2) > 1e-18:
        candidate_ys.insert(0, cy)
    best_span = -1.0
    best_pt = None
    for y in candidate_ys:
        xs = []
        for i in range(n):
            x0, y0 = float(pts[i][0]), float(pts[i][1])
            x1, y1 = float(pts[(i + 1) % n][0]), float(pts[(i + 1) % n][1])
            if (y0 <= y < y1) or (y1 <= y < y0):
                xs.append(x0 + (y - y0) * (x1 - x0) / (y1 - y0))
        xs.sort()
        for k in range(0, len(xs) - 1, 2):
            span = xs[k + 1] - xs[k]
            if span > best_span:
                best_span = span
                best_pt = ((xs[k] + xs[k + 1]) * 0.5, y)
    if best_pt is not None:
        return best_pt
    return (
        sum(float(p[0]) for p in pts) / n,
        sum(float(p[1]) for p in pts) / n,
    )


def _polygon_centroid_point(geometry, precision=6):
    """Convert a Point, Polygon, or MultiPolygon GeoJSON geometry to a compact WGS84 interior Point."""
    if not isinstance(geometry, dict):
        return None
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if gtype == "Point" and isinstance(coords, list) and len(coords) >= 2:
        return {"type": "Point", "coordinates": _round_coord_pair(coords, precision)}
    ring = None
    if gtype == "Polygon" and isinstance(coords, list) and coords:
        ring = coords[0]
    elif gtype == "MultiPolygon" and isinstance(coords, list) and coords:
        best_ring = None
        best_area = -1.0
        for poly in coords:
            if isinstance(poly, list) and poly and isinstance(poly[0], list):
                cand = [pt for pt in poly[0] if isinstance(pt, list) and len(pt) >= 2]
                if len(cand) > 1 and cand[0][:2] == cand[-1][:2]:
                    cand = cand[:-1]
                area = abs(_ring_signed_area(cand))
                if best_ring is None or area > best_area:
                    best_ring = poly[0]
                    best_area = area
        ring = best_ring
    if not isinstance(ring, list) or not ring:
        return None
    pts = [pt for pt in ring if isinstance(pt, list) and len(pt) >= 2]
    if not pts:
        return None
    if len(pts) > 1 and pts[0][:2] == pts[-1][:2]:
        pts = pts[:-1]
    lon, lat = _polygon_interior_point(pts)
    return {"type": "Point", "coordinates": [round(lon, precision), round(lat, precision)]}


def _parse_int_safe(raw, default=0):
    try:
        return int(float(raw)) if raw is not None and str(raw).strip() != "" else default
    except (TypeError, ValueError):
        return default


def _parse_speed_mph(raw, default=0):
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    match = re.search(r"(\d+)", text)
    if not match:
        return default
    try:
        return int(match.group(1))
    except ValueError:
        return default


def _is_soft_surface(raw_surface):
    low = str(raw_surface or "").strip().lower()
    if not low:
        return False
    return any(
        tok in low
        for tok in (
            "crusher",
            "natural",
            "dirt",
            "gravel",
            "road base",
            "aggregate",
            "unpaved",
            "soil",
            "native",
            "soft",
            "sand",
            "rock",
            "grass",
            "stone",
        )
    )


def _is_hard_surface(raw_surface):
    low = str(raw_surface or "").strip().lower()
    if not low:
        return False
    if any(
        tok in low
        for tok in ("concrete", "asphalt", "asphault", "hard", "boardwalk", "deck", "brick", "chip")
    ):
        return True
    return bool(re.search(r"\bpaved\b", low))


# --- City & County of Denver Normalizers (City tier: priority 10 / HIN 12 / Streets 15) ---

def normalize_denver_bike_facility(feature):
    """Normalize Denver Open Data Bike Facilities (FeatureServer/450) into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None

    fac = str(properties.get("FACILITY_TYPE_EXISTING") or "").strip()
    fac_low = fac.lower()
    if not fac or fac_low == "none":
        return None, None
    # Note: STATUS in Denver_Bicycle_Facilities_ODC reflects future upgrade project status
    # (e.g. 'Unfunded' for an already-built bike lane planned for a future upgrade);
    # FACILITY_TYPE_EXISTING itself is the authoritative indicator of on-the-ground infrastructure.

    name = str(properties.get("STREET_NAME") or "Denver Bikeway").strip() or "Denver Bikeway"
    geom = round_geometry_coords(geometry)

    if fac_low == "trail":
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "denver",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Denver_BikeFacilities",
                "COMFORT_CLASS": "hard_surface",
            },
        }
    if fac_low == "shared sidewalk":
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Sidewalk",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "denver",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Denver_BikeFacilities",
                "SOURCE_TRAIL_TYPE": "detached sidewalk",
                "COMFORT_CLASS": "hard_surface",
            },
        }

    if fac_low == "protected bike lane":
        stress, facility_type = "Low", "Protected Bike Lane"
    elif fac_low in {"bike lane", "buffered bike lane"}:
        stress, facility_type = "None", "On-Street Bike Lane"
    elif fac_low in {"neighborhood bikeway", "shared street", "car-free street"}:
        stress, facility_type = "Low", "Designated Bike Route"
    else:
        return None, None

    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geom,
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": facility_type,
            "STREETNAME": name,
            "SOURCE_REGION": "denver",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Denver_BikeFacilities",
            "SOURCE_CLASS": fac,
        },
    }, None


def normalize_denver_street_stress(feature):
    """Normalize Denver ODC_TRANS_STREET_L into canonical street BLTS stress (priority 15)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    vol = str(properties.get("VOLCLASS") or "").strip().upper()
    func = str(properties.get("FUNCLASS") or "").strip().lower()
    speed = _parse_int_safe(properties.get("SPEEDLIMIT"), 0)

    if vol == "OUTSIDECCD":
        return None
    is_arterial_func = any(k in func for k in ("arterial", "pri art", "minor art", "freeway", "interstate"))
    if speed >= 35 or is_arterial_func or (vol == "ARTERIAL" and (speed >= 30 or speed == 0)):
        stress = "High"
    elif vol == "LOCAL" and (0 < speed <= 25 or speed == 0):
        # Denver lowered residential speed limits to 20 mph; many LOCAL streets carry legacy Collector FUNCLASS tags
        stress = "Low"
    elif speed >= 30 or "coll" in func or vol == "ARTERIAL":
        stress = "Medium"
    elif (0 < speed <= 25) or "local" in func:
        stress = "Low"
    else:
        return None

    street_name = str(properties.get("FULLNAME") or properties.get("NAME") or "Denver Street").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": street_name,
            "SPEEDLIMIT": speed if speed > 0 else None,
            "SOURCE_REGION": "denver",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Denver_Streets",
            "SOURCE_CLASS": vol or func,
        },
    }


def normalize_denver_hin(feature):
    """Normalize Denver Vision Zero High Injury Network (priority 12: overrides plain street stress, not bike lanes)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    street_name = str(properties.get("StreetName") or "Denver High Injury Corridor").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": "High",
            "FACILITYTYPE": "None",
            "STREETNAME": street_name,
            "SOURCE_REGION": "denver",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_HIN,
            "SOURCE_LAYER": "Denver_HIN",
            "SOURCE_CLASS": f"Tier {properties.get('Tier') or ''}".strip(),
        },
    }


def normalize_denver_park_trail(feature):
    """Normalize Denver ODC_TRANS_PARKTRAILSWALKS_L into canonical off-street paths."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None

    type_class = str(properties.get("TYPE_CLASS") or "").strip().lower()
    primary_use = str(properties.get("PRIMARY_USE") or "").strip().lower()
    if primary_use == "running track":
        return None
    # Skip narrow pedestrian ROW sidewalks & ramps unless wide (>= 8 ft)
    width_ft = _parse_int_safe(properties.get("WIDTH_FT"), 0)
    if type_class in {"right of way walk", "access/ramp"} and width_ft < 8:
        return None
    if type_class not in {"regional", "neighborhood", "park circulation", "minor trail", "minor", "mountain", "right of way walk", "access/ramp", ""}:
        return None

    surface = str(properties.get("SURFACE_TYPE") or "").strip()
    if _is_soft_surface(surface):
        facility_type = "Soft Surface Trail"
        comfort = "soft_surface"
    elif _is_hard_surface(surface) or type_class in {"regional", "neighborhood", "park circulation"}:
        facility_type = "Multi-Use Path"
        comfort = "hard_surface"
    else:
        facility_type = "Soft Surface Trail"
        comfort = "soft_surface"

    name = str(properties.get("TRAIL_NAME") or properties.get("LOCATION") or "Denver Park Trail").strip()
    props = {
        "FACILITYTYPE": facility_type,
        "BICYCLES": "Yes",
        "EBIKE": "Yes",
        "NAME": name,
        "SOURCE_REGION": "denver",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Denver_ParkTrails",
        "SOURCE_SURFACE_TYPE": surface,
        "COMFORT_CLASS": comfort,
    }
    if width_ft > 0:
        props["WIDTH_FT"] = width_ft
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": props,
    }


def normalize_denver_unpaved_trail(feature):
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": "Denver Unpaved Trail",
            "SOURCE_REGION": "denver",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Denver_UnpavedTrails",
            "SOURCE_SURFACE_TYPE": "Unpaved",
            "COMFORT_CLASS": "soft_surface",
        },
    }


def normalize_denver_playground(feature):
    properties = feature.get("properties") or {}
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    location = str(properties.get("LOCATION") or "").strip()
    if not location:
        return None
    name = location if "playground" in location.lower() else f"{location} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("OBJECTID"),
            "PROPNAME": location,
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "SOURCE_REGION": "denver",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Denver_Playgrounds",
        },
    }


# --- City of Westminster Normalizers (City tier: priority 10 / Streets 15) ---

def normalize_westminster_bike_lane(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    raw_fac = str(properties.get("FacilityType") or "").strip()
    low = raw_fac.lower()
    if "bike lane" in low:
        stress, facility_type = "None", "On-Street Bike Lane"
    elif "sharrow" in low:
        stress, facility_type = "Low", "Designated Bike Route"
    else:
        return None
    name = str(properties.get("Name") or "Westminster Bikeway").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": facility_type,
            "STREETNAME": name,
            "SOURCE_REGION": "westminster",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Westminster_OnStreetBikeLanes",
            "SOURCE_CLASS": raw_fac,
        },
    }


def normalize_westminster_street_stress(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    cls = _parse_int_safe(properties.get("CLASSIFICATION"), -9999)
    speed = _parse_int_safe(properties.get("SPEEDLIMIT"), 0)
    if speed >= 35 or cls in {3, 4}:
        stress = "High"
    elif speed >= 30 or cls == 2:
        stress = "Medium"
    elif cls in {1, 6} or (0 < speed <= 25):
        stress = "Low"
    else:
        return None
    name = str(properties.get("STREETNAME") or "Westminster Street").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SPEEDLIMIT": speed if speed > 0 else None,
            "SOURCE_REGION": "westminster",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Westminster_Streets",
            "SOURCE_CLASS": str(cls),
        },
    }


def normalize_westminster_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    bike = str(properties.get("Bike") or "Yes").strip().lower()
    bicycles = "No" if bike in {"no", "n", "false", "0"} else "Yes"
    surface = str(properties.get("TrailSurface") or "").strip()
    if _is_soft_surface(surface):
        facility_type, comfort = "Soft Surface Trail", "soft_surface"
    else:
        facility_type, comfort = "Multi-Use Path", "hard_surface"
    name = str(properties.get("TrailName") or "Westminster Trail").strip()
    width_ft = _parse_int_safe(properties.get("TrailWidth"), 0)
    props = {
        "FACILITYTYPE": facility_type,
        "BICYCLES": bicycles,
        "EBIKE": "No" if bicycles == "No" else "Yes",
        "NAME": name,
        "SOURCE_REGION": "westminster",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Westminster_CityTrails",
        "SOURCE_SURFACE_TYPE": surface,
        "COMFORT_CLASS": comfort,
    }
    if width_ft > 0:
        props["WIDTH_FT"] = width_ft
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": props,
    }


def normalize_westminster_playground(feature):
    properties = feature.get("properties") or {}
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    park_name = str(properties.get("PARK_NAME") or properties.get("PARK_LABEL") or "").strip()
    if not park_name:
        return None
    name = park_name if "playground" in park_name.lower() else f"{park_name} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("OBJECTID"),
            "PROPNAME": park_name,
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "SOURCE_REGION": "westminster",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Westminster_Playgrounds",
        },
    }


# --- City of Arvada Normalizers (City tier: priority 10 / Streets 15) ---

def normalize_arvada_trail(feature, source_layer="Arvada_Trails"):
    """Normalize Arvada Trails / Local_and_Connecting into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None

    status = str(properties.get("STATUS") or "").strip().upper()
    proposed = str(properties.get("PROPOSED") or "").strip().upper()
    if "CONSTRUCTION" in status or "PROPOSED" in status or proposed in {"YES", "Y", "TRUE", "1"}:
        return None, None

    raw_type = str(properties.get("TYPE") or "").strip()
    low_type = raw_type.lower()
    surface = str(properties.get("SURFACE") or "").strip()
    low_surf = surface.lower()
    name = str(properties.get("NAME") or properties.get("STREET") or "Arvada Trail").strip() or "Arvada Trail"
    geom = round_geometry_coords(geometry)

    if "bike route - striped" in low_type:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "On-Street Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "arvada",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": source_layer,
                "SOURCE_CLASS": raw_type,
            },
        }, None
    if "bike route - share the road" in low_type:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Designated Bike Route",
                "STREETNAME": name,
                "SOURCE_REGION": "arvada",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": source_layer,
                "SOURCE_CLASS": raw_type,
            },
        }, None
    if "out of city" in low_type:
        return None, None
    if low_surf == "street":
        return None, None

    is_soft = "soft" in low_type or _is_soft_surface(surface)
    facility_type = "Soft Surface Trail" if is_soft else "Multi-Use Path"
    return None, {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geom,
        "properties": {
            "FACILITYTYPE": facility_type,
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "SOURCE_REGION": "arvada",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": source_layer,
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        },
    }


def normalize_arvada_street_stress(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    cls = str(properties.get("CLASS_DESC") or "").strip().upper()
    speed = _parse_int_safe(properties.get("SPEEDLIMIT"), 0)
    if speed >= 35 or cls in {"2 LANE ART", "4 LANE ART", "STATE HWY", "US HWY", "INTERSTATE", "RAMP"}:
        stress = "High"
    elif speed >= 30 or cls == "COLLECTOR":
        stress = "Medium"
    elif cls in {"LOCAL ROAD", "PVT LOCAL", "ALLEY"} or (0 < speed <= 25):
        stress = "Low"
    else:
        return None
    name = str(properties.get("STREET_NAM") or properties.get("FEANME") or "Arvada Street").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SPEEDLIMIT": speed if speed > 0 else None,
            "SOURCE_REGION": "arvada",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Arvada_Streets",
            "SOURCE_CLASS": cls,
        },
    }


# --- City of Lakewood & Wheat Ridge Normalizers (City tier: priority 10) ---

def normalize_lakewood_onstreet(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    fac = str(properties.get("BikeFacilityType") or "").strip()
    low = fac.lower()
    if "separated" in low or "protected" in low:
        stress, facility_type = "Low", "Protected Bike Lane"
    elif "bike lane" in low:
        stress, facility_type = "None", "On-Street Bike Lane"
    elif "neighborhood bikeway" in low or "signed" in low:
        stress, facility_type = "Low", "Designated Bike Route"
    else:
        return None
    name = str(properties.get("RoadName") or "Lakewood Bikeway").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": facility_type,
            "STREETNAME": name,
            "SOURCE_REGION": "lakewood",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Lakewood_OnStreetBike",
            "SOURCE_CLASS": fac,
        },
    }


def normalize_lakewood_trail(feature, source_layer="Lakewood_Trails"):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    bike_raw = str(properties.get("Bike") or "Yes").strip().lower()
    bicycles = "No" if bike_raw in {"no", "n", "false", "0"} else "Yes"
    ebike_raw = str(properties.get("EBike") or "Yes").strip().lower()
    ebike = "No" if (bicycles == "No" or ebike_raw in {"no", "n", "false", "0"}) else "Yes"
    surface = str(properties.get("Surface") or "").strip()
    is_soft = _is_soft_surface(surface)
    name = str(properties.get("TrailName") or properties.get("Name") or "Lakewood Trail").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
            "BICYCLES": bicycles,
            "EBIKE": ebike,
            "NAME": name,
            "SOURCE_REGION": "lakewood",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": source_layer,
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        },
    }


def normalize_wheat_ridge_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    surface = str(properties.get("surface") or "").strip()
    is_soft = _is_soft_surface(surface)
    name = str(properties.get("name") or properties.get("name_1") or "Wheat Ridge Trail").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "SOURCE_REGION": "wheat_ridge",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "WheatRidge_Trails",
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        },
    }


# --- Town of Erie Normalizers (City tier: priority 10 / Streets 15) ---

def normalize_erie_trail(feature):
    """Normalize Erie OpenData/23 into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    status = str(properties.get("TRAILSTATUS_ER") or "").strip().lower()
    if status in {"proposed", "planned", "closed", "retired"}:
        return None, None
    raw_type = str(properties.get("TRAIL_TYPE_ER") or "").strip().upper()
    if raw_type in {"SIDEWALK", "MAINTENANCE ONLY", "GOLF COURSE - PRIVATE"}:
        return None, None
    name = str(properties.get("NAME") or "Erie Trail").strip()
    geom = round_geometry_coords(geometry)
    if raw_type == "BIKE LANE":
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "On-Street Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "erie",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Erie_Trails",
                "SOURCE_CLASS": raw_type,
            },
        }, None
    surface = str(properties.get("SURFTYPE") or "").strip()
    if surface.upper() == "MAINTENANCE ONLY":
        return None, None
    is_soft = _is_soft_surface(surface) or raw_type in {"SINGLETRACK", "PRIMITIVE"}
    width_ft = _parse_int_safe(properties.get("WIDTH"), 0)
    props = {
        "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
        "BICYCLES": "Yes",
        "EBIKE": "Yes",
        "NAME": name,
        "SOURCE_REGION": "erie",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Erie_Trails",
        "SOURCE_SURFACE_TYPE": surface,
        "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
    }
    if width_ft > 0:
        props["WIDTH_FT"] = width_ft
    return None, {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geom,
        "properties": props,
    }


def normalize_erie_street_stress(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    fclass = str(properties.get("ERIEFUNCLASS") or "").strip().lower()
    if any(k in fclass for k in ("arterial", "highway", "freeway", "expressway")):
        stress = "High"
    elif "collector" in fclass:
        stress = "Medium"
    elif "local" in fclass or "residential" in fclass:
        stress = "Low"
    else:
        return None
    name = str(properties.get("street") or properties.get("STREETNAME") or "Erie Street").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SOURCE_REGION": "erie",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Erie_Streets",
            "SOURCE_CLASS": fclass,
        },
    }


# --- Jefferson County Normalizers (County tier: priority 20 / Streets 25) ---

def normalize_jeffco_bike_network(feature):
    """Normalize JeffCo BikeNetworkCountywide2018 into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    status = str(properties.get("STATUS") or "").strip().upper()
    if status and status != "EXISTING":
        return None, None

    fac_type = str(properties.get("FACILITY_TYPE") or "").strip().upper()
    fac_detail = str(properties.get("FACILITY_DETAIL") or "").strip().upper()
    surface = str(properties.get("SURFACE_TYPE") or "").strip()
    name = str(properties.get("BIKEWAY_NAME") or properties.get("CORRIDOR") or "JeffCo Bikeway").strip()
    geom = round_geometry_coords(geometry)

    if fac_type == "SHARED USE PATH":
        is_soft = _is_soft_surface(surface)
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "jeffco",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
                "SOURCE_LAYER": "JeffCo_BikeNetwork",
                "SOURCE_SURFACE_TYPE": surface,
                "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
            },
        }
    if fac_type == "SIDEWALK":
        return None, None

    speed = _parse_int_safe(properties.get("STREET_SPEED_LIMIT"), 0)
    if fac_detail == "PROTECTED":
        stress, mapped_fac = "Low", "Protected Bike Lane"
    elif fac_type == "BIKE LANE" or fac_detail in {"BIKE LANE", "BUFFERED"}:
        stress, mapped_fac = "None", "On-Street Bike Lane"
    elif fac_type in {"SIGNED ROUTE", "SHARED LANE"}:
        stress, mapped_fac = ("Medium" if speed >= 35 else "Low"), "Designated Bike Route"
    elif fac_type == "PAVED SHOULDER":
        stress, mapped_fac = "None", "Bikeable Shoulder"
    else:
        return None, None

    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geom,
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": mapped_fac,
            "STREETNAME": name,
            "SPEEDLIMIT": speed if speed > 0 else None,
            "SOURCE_REGION": "jeffco",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "JeffCo_BikeNetwork",
            "SOURCE_CLASS": f"{fac_type}:{fac_detail}".strip(":"),
        },
    }, None


def normalize_jeffco_open_space_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    use_type = str(properties.get("USE_TYPE") or "").strip().lower()
    if use_type in {"hike only", "hike and horse only"}:
        bicycles = "No"
    else:
        bicycles = "Yes"
    name = str(properties.get("TRAIL_NAME") or properties.get("PARK_NAME") or "JeffCo Open Space Trail").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail",
            "BICYCLES": bicycles,
            "EBIKE": "No" if bicycles == "No" else "Yes",
            "NAME": name,
            "SOURCE_REGION": "jeffco",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "JeffCo_OpenSpaceTrails",
            "SOURCE_SURFACE_TYPE": "Natural",
            "COMFORT_CLASS": "soft_surface",
        },
    }


def normalize_jeffco_street_class(feature, layer_id):
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    # Layers: 0=Freeway, 1=Parkway, 2=Principal Art, 3=Minor Art, 4=Major Coll, 5=Collector, 6=Residential
    if layer_id in {0, 1, 2, 3}:
        stress = "High"
    elif layer_id in {4, 5}:
        stress = "Medium"
    elif layer_id == 6:
        stress = "Low"
    else:
        return None
    properties = feature.get("properties") or {}
    name = str(properties.get("STREET_NAME") or "JeffCo Street").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SOURCE_REGION": "jeffco",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY_STREET,
            "SOURCE_LAYER": f"JeffCo_StreetClass_{layer_id}",
        },
    }


# --- Adams County Normalizers (County tier: priority 20 / Streets 25) ---

def normalize_adams_county_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status and status != "existing":
        return None
    surface = str(properties.get("SURFACE") or "").strip()
    is_soft = _is_soft_surface(surface)
    name = str(properties.get("NAME") or properties.get("CORRIDOR") or "Adams County Trail").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "SOURCE_REGION": "adams_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "AdamsCounty_Trails",
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        },
    }


def normalize_adams_county_road(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    cls = str(properties.get("ROAD_CLASS") or "").strip().lower()
    if any(k in cls for k in ("arterial", "expressway", "freeway", "tollway", "ramp", "major")):
        stress = "High"
    elif any(k in cls for k in ("collector", "minor")):
        stress = "Medium"
    elif cls in {"local", "private"}:
        stress = "Low"
    else:
        return None
    name = str(properties.get("FULLSTREETNAME") or properties.get("STREETNAME") or "Adams County Road").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SOURCE_REGION": "adams_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY_STREET,
            "SOURCE_LAYER": "AdamsCounty_Roads",
            "SOURCE_CLASS": cls,
        },
    }


# --- South Denver Metro Normalizers ---

def normalize_littleton_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    surface = str(properties.get("SURFTYPE") or "").strip()
    is_soft = _is_soft_surface(surface) or "wood" in surface.lower()
    name = str(properties.get("NAME") or "Littleton Trail").strip() or "Littleton Trail"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "SOURCE_REGION": "littleton",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Littleton_Trails",
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        },
    }


def normalize_littleton_street(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    roadclass = str(properties.get("ROADCLASS") or "").strip().lower()
    speed = _parse_speed_mph(properties.get("SPEEDLIMIT"), 0)
    lanes = _parse_int_safe(properties.get("NUMLANES"), 0)
    adt = _parse_int_safe(properties.get("ADT"), 0)
    pribike = str(properties.get("PRIBIKE") or "").strip().lower()
    name = str(properties.get("FULLNAME") or "Littleton Street").strip() or "Littleton Street"

    if pribike == "yes":
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": round_geometry_coords(geometry),
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Designated Bike Route",
                "STREETNAME": name,
                "SPEEDLIMIT": speed if speed > 0 else None,
                "SOURCE_REGION": "littleton",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Littleton_PrimaryBikeRoutes",
                "SOURCE_CLASS": roadclass or "primary_bike",
            },
        }

    if any(k in roadclass for k in ("arterial", "highway", "freeway", "expressway", "commercial corridor")):
        stress = "High"
    elif speed >= 40 or lanes >= 4 or adt >= 10000:
        stress = "High"
    elif "local" in roadclass and (speed == 0 or speed <= 30) and (lanes == 0 or lanes <= 2):
        stress = "Low"
    elif "collector" in roadclass:
        stress = "Medium" if (speed >= 35 or adt >= 5000) else "Low" if (0 < speed <= 25 and lanes <= 2) else "Medium"
    elif 0 < speed <= 25 and (lanes == 0 or lanes <= 2):
        stress = "Low"
    elif speed >= 35:
        stress = "Medium"
    else:
        return None

    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SPEEDLIMIT": speed if speed > 0 else None,
            "SOURCE_REGION": "littleton",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Littleton_Streets",
            "SOURCE_CLASS": roadclass,
        },
    }


def normalize_englewood_bike_route(feature):
    """Normalize Englewood BikeRoutes (MapServer/0) into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status != "existing":
        return None, None

    layer = str(properties.get("Layer") or "").strip().lower()
    rtype = str(properties.get("Type") or "").strip().lower()
    name = str(properties.get("NAME") or properties.get("Street_nam") or "Englewood Bike Route").strip()
    geom = round_geometry_coords(geometry)

    if layer == "off-street" or "off-street" in layer or "trail" in rtype:
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name or "Englewood Path",
                "SOURCE_REGION": "englewood",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Englewood_BikeRoutes",
                "COMFORT_CLASS": "hard_surface",
            },
        }

    if "striped" in rtype and "not striped" not in rtype:
        stress, mapped_fac = "None", "On-Street Bike Lane"
    elif any(k in rtype for k in ("sharrow", "not striped", "local", "regional", "signed", "route", "bike")) or layer == "on-street":
        stress, mapped_fac = "Low", "Designated Bike Route"
    else:
        return None, None

    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geom,
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": mapped_fac,
            "STREETNAME": name or "Englewood Bike Route",
            "SOURCE_REGION": "englewood",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Englewood_BikeRoutes",
            "SOURCE_CLASS": f"{layer}:{rtype}".strip(":"),
        },
    }, None


def normalize_englewood_trail(feature):
    """Normalize Englewood Trails (MapServer/0) into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status != "existing":
        return None, None
    usage = str(properties.get("USAGE") or "").strip().lower()
    ttype = str(properties.get("TYPE") or "").strip().lower()
    if "equestrian" in usage or "equestrian" in ttype or "no public" in usage or "hiking only" in usage or "hike only" in usage:
        return None, None

    surface = str(properties.get("SURFACE") or "").strip()
    name = str(properties.get("TRAIL_NAME") or "Englewood Trail").strip() or "Englewood Trail"
    geom = round_geometry_coords(geometry)

    if ttype in {"streetlane", "bike lane", "bikelane"}:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "On-Street Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "englewood",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Englewood_Trails",
                "SOURCE_CLASS": ttype,
            },
        }, None
    if ttype in {"bikeroute", "bike route"}:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Designated Bike Route",
                "STREETNAME": name,
                "SOURCE_REGION": "englewood",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Englewood_Trails",
                "SOURCE_CLASS": ttype,
            },
        }, None

    is_soft = _is_soft_surface(surface) or "soft" in ttype or "unpaved" in ttype
    return None, {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": geom,
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "SOURCE_REGION": "englewood",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Englewood_Trails",
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        },
    }


def normalize_englewood_road(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().upper()
    if status and status != "PUBLIC ROW":
        return None
    new_class = str(properties.get("NEW_CLASS") or "").strip()
    # NEW_CLASS: '1'=Arterial (Evans/Broadway), '4'/'6'=Local/Cul-de-sac; skip '5' ramps and leave '2'/'3' neutral
    if new_class == "1":
        stress = "High"
    elif new_class in {"4", "6"}:
        stress = "Low"
    else:
        return None
    name = str(properties.get("FULL_NAME") or "Englewood Street").strip() or "Englewood Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SOURCE_REGION": "englewood",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Englewood_Roads",
            "SOURCE_CLASS": new_class,
        },
    }


def normalize_sheridan_bike_facility(feature):
    """Normalize Sheridan Bicycle_Facilities (STATUS encodes facility type!) into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    status = str(properties.get("STATUS") or "").strip().lower()
    surface = str(properties.get("SURFACE") or "").strip()
    name = str(properties.get("TRAIL_NAME") or "Sheridan Bikeway").strip() or "Sheridan Bikeway"
    geom = round_geometry_coords(geometry)

    if status == "trail":
        is_soft = _is_soft_surface(surface)
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "sheridan",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Sheridan_BikeFacilities",
                "SOURCE_SURFACE_TYPE": surface,
                "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
            },
        }
    if "dedicated lane" in status or "bike lane" in status:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "On-Street Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "sheridan",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Sheridan_BikeFacilities",
                "SOURCE_CLASS": status,
            },
        }, None
    if "bike-friendly" in status or "bike friendly" in status or "route" in status:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Designated Bike Route",
                "STREETNAME": name,
                "SOURCE_REGION": "sheridan",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Sheridan_BikeFacilities",
                "SOURCE_CLASS": status,
            },
        }, None
    return None, None


def normalize_greenwood_village_trail(feature):
    """Normalize Greenwood Village Sidewalk & Trail System into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    status = str(properties.get("FEATURE_STATUS") or "").strip().lower()
    if status != "existing":
        return None, None

    ttype = str(properties.get("TRAIL_TYPE") or "").strip().lower()
    surface = str(properties.get("SURFACE_TYPE") or "").strip()
    name = str(properties.get("NAME") or "Greenwood Village Trail").strip() or "Greenwood Village Trail"
    geom = round_geometry_coords(geometry)

    if ttype == "road":
        return None, None
    if "bike lane" in ttype:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "On-Street Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "greenwood_village",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "GreenwoodVillage_Trails",
                "SOURCE_CLASS": ttype,
            },
        }, None
    if ttype == "wide sidewalk":
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Sidewalk",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "greenwood_village",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "GreenwoodVillage_Trails",
                "SOURCE_TRAIL_TYPE": "detached sidewalk",
                "SOURCE_SURFACE_TYPE": surface,
                "COMFORT_CLASS": "hard_surface",
            },
        }
    if ttype == "sidewalk":
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Sidewalk",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "greenwood_village",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "GreenwoodVillage_Trails",
                "SOURCE_TRAIL_TYPE": "sidewalk",
                "SOURCE_SURFACE_TYPE": surface,
                "COMFORT_CLASS": "hard_surface",
            },
        }
    if "public trail" in ttype or "trail" in ttype:
        is_soft = _is_soft_surface(surface)
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "greenwood_village",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "GreenwoodVillage_Trails",
                "SOURCE_SURFACE_TYPE": surface,
                "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
            },
        }
    return None, None


def normalize_greenwood_village_playground(feature):
    properties = feature.get("properties") or {}
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    park_name = str(properties.get("PARK_NAME") or properties.get("DESCRIPTION") or "").strip()
    if not park_name:
        return None
    name = park_name if "playground" in park_name.lower() else f"{park_name} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("OBJECTID"),
            "PROPNAME": park_name,
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "SOURCE_REGION": "greenwood_village",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "GreenwoodVillage_Playgrounds",
        },
    }


def normalize_centennial_trail(feature):
    """Normalize Centennial Trails & Bike Paths into (stress_feature, offstreet_feature)."""
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    ttype = str(properties.get("Type") or "").strip().lower()
    surface = str(properties.get("Surface") or "").strip()
    name = str(properties.get("NAME") or "Centennial Bikeway").strip() or "Centennial Bikeway"
    geom = round_geometry_coords(geometry)

    if "dedicated lane" in ttype or "bike lane" in ttype:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "None",
                "FACILITYTYPE": "On-Street Bike Lane",
                "STREETNAME": name,
                "SOURCE_REGION": "centennial",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Centennial_Trails",
                "SOURCE_CLASS": ttype,
            },
        }, None
    if "shared lane" in ttype or "on-street" in ttype:
        return {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": "Low",
                "FACILITYTYPE": "Designated Bike Route",
                "STREETNAME": name,
                "SOURCE_REGION": "centennial",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Centennial_Trails",
                "SOURCE_CLASS": ttype,
            },
        }, None
    if "off-street" in ttype or "trail" in ttype or not ttype:
        is_soft = _is_soft_surface(surface) and not _is_hard_surface(surface)
        return None, {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
                "BICYCLES": "Yes",
                "EBIKE": "Yes",
                "NAME": name,
                "SOURCE_REGION": "centennial",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Centennial_Trails",
                "SOURCE_SURFACE_TYPE": surface,
                "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
            },
        }
    return None, None


def normalize_centennial_street(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status in {"retired", "vacated", "private", "interstate", "proposed"}:
        return None
    road_use = str(properties.get("RoadUse") or "").strip().lower()
    if any(k in road_use for k in ("private", "interstate", "vacated", "retired")):
        return None

    eng = str(properties.get("ENGINEER") or "").strip().lower()
    lanes = _parse_int_safe(properties.get("LANES"), 0)
    speed = _parse_speed_mph(properties.get("SPEEDLIMIT"), 0)

    if any(k in eng for k in ("major arterial", "minor arterial", "arterial", "highway", "freeway", "expressway")):
        stress = "High"
    elif lanes >= 4 or speed >= 40:
        stress = "High"
    elif "local" in eng and (lanes == 0 or lanes <= 2) and (speed == 0 or speed <= 30):
        stress = "Low"
    elif "minor collector" in eng:
        stress = "Low" if (0 < speed <= 25 and (lanes == 0 or lanes <= 2)) else "Medium"
    elif "collector" in eng:
        stress = "Medium"
    elif 0 < speed <= 25 and (lanes == 0 or lanes <= 2):
        stress = "Low"
    elif speed >= 35:
        stress = "Medium"
    else:
        return None

    name = str(properties.get("FULLNAME") or "Centennial Street").strip() or "Centennial Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SPEEDLIMIT": speed if speed > 0 else None,
            "SOURCE_REGION": "centennial",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Centennial_Streets",
            "SOURCE_CLASS": eng,
        },
    }


def normalize_ssprd_major_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    name = str(properties.get("Name") or "South Suburban Trail").strip() or "South Suburban Trail"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "SOURCE_REGION": "ssprd",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "SSPRD_MajorTrails",
            "COMFORT_CLASS": "hard_surface",
        },
    }


def normalize_ssprd_trail_inventory(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    tclass = str(properties.get("Trail_Classification") or "").strip().lower()
    location = str(properties.get("Location") or "").strip().lower()
    if "facility sidewalk" in tclass or "facility sidewalk" in location or tclass == "sidewalk":
        return None
    surface = str(properties.get("Surface") or "").strip()
    is_soft = _is_soft_surface(surface)
    park_name = str(properties.get("Park_Name") or "").strip()
    name = f"{park_name} Trail" if park_name and "trail" not in park_name.lower() else (park_name or "South Suburban Trail")
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "SOURCE_REGION": "ssprd",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "SSPRD_TrailsInventory",
            "SOURCE_SURFACE_TYPE": surface,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        },
    }


def normalize_ssprd_playground(feature, park_names_by_gis_id=None):
    properties = feature.get("properties") or {}
    if str(properties.get("Is_Playground_There") or "").strip().lower() != "yes":
        return None
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    gis_id = str(properties.get("GIS_ID") or "").strip()
    raw_park = str(properties.get("Park_Name") or "").strip()
    resolved_park = (park_names_by_gis_id or {}).get(gis_id, "").strip()
    if not resolved_park and raw_park and not raw_park.isdigit():
        resolved_park = raw_park
    if not resolved_park:
        resolved_park = "South Suburban Park"
    name = resolved_park if "playground" in resolved_park.lower() else f"{resolved_park} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("OBJECTID"),
            "GIS_ID": gis_id or None,
            "PROPNAME": resolved_park,
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "SOURCE_REGION": "ssprd",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "SSPRD_Playgrounds",
        },
    }


def normalize_arapahoe_county_street(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    cls = str(properties.get("CLASSIFICATION") or "").strip().lower()
    # Leave 'collector' and 'secondary collector' neutral (residential cul-de-sacs carry Secondary Collector tags)
    if any(k in cls for k in ("arterial", "state highway", "us highway", "toll road", "freeway", "expressway", "interstate")):
        stress = "High"
    elif cls == "minor" or cls == "local":
        stress = "Low"
    else:
        return None
    name = str(properties.get("FULL_NAME") or "Arapahoe County Street").strip() or "Arapahoe County Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SOURCE_REGION": "arapahoe_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY_STREET,
            "SOURCE_LAYER": "ArapahoeCounty_Streets",
            "SOURCE_CLASS": cls,
        },
    }


def normalize_douglas_county_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().upper()
    if status != "EXISTING":
        return None
    desc = str(properties.get("DESCRIPTIO") or "").strip().upper()
    if desc == "OHV" or "OHV" in desc:
        return None
    is_soft = "UNPAVED" in desc or _is_soft_surface(desc)
    name = str(properties.get("NAME") or "Douglas County Trail").strip() or "Douglas County Trail"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "SOURCE_REGION": "douglas_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "DouglasCounty_Trails",
            "SOURCE_SURFACE_TYPE": desc,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        },
    }


def normalize_douglas_county_playground(feature):
    properties = feature.get("properties") or {}
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    park_name = str(
        properties.get("DC_Playground_Name")
        or properties.get("DC_Park_Name")
        or properties.get("Park")
        or ""
    ).strip()
    if not park_name:
        return None
    name = park_name if "playground" in park_name.lower() else f"{park_name} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("OBJECTID"),
            "PROPNAME": str(properties.get("DC_Park_Name") or properties.get("Park") or park_name).strip(),
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "SOURCE_REGION": "douglas_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "DouglasCounty_Playgrounds",
        },
    }


# --- DRCOG High Injury Network & Traffic Signals ---

def normalize_drcog_hin(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    name = str(properties.get("NAME") or properties.get("HWYNAME") or "DRCOG High Injury Corridor").strip()
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": "High",
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "SOURCE_REGION": "drcog",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_REGIONAL_HIN,
            "SOURCE_LAYER": "DRCOG_HIN",
            "SOURCE_CLASS": str(properties.get("CRIT_COR") or "HIN").strip(),
        },
    }


def normalize_drcog_traffic_signal(feature):
    properties = feature.get("properties") or {}
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    return {
        "type": "Feature",
        "id": feature.get("id") or properties.get("DRCOGID"),
        "geometry": pt,
        "properties": {
            "DRCOGID": properties.get("DRCOGID"),
            "AGENCY": str(properties.get("Agency") or "").strip(),
            "COUNTY": str(properties.get("County") or "").strip(),
            "MAJOR_ST": str(properties.get("MajorSt") or "").strip(),
            "MINOR_ST": str(properties.get("MinorSt") or "").strip(),
            "SOURCE_REGION": "drcog",
        },
    }


# --- Fetch & Wrap Helpers ---

def _build_collection(features, source_urls, label, validate_lines=True):
    bounds = (
        validate_line_collection(features, label=label)
        if validate_lines
        else validate_point_collection(features, label=label)
    )
    checksum = hashlib.sha256(json.dumps(features, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    metadata = {
        "source_urls": source_urls if isinstance(source_urls, list) else [source_urls],
        "retrieved_at": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "feature_count": len(features),
        "sha256": checksum,
    }
    if bounds is not None:
        metadata["bounds"] = bounds
    return {
        "type": "FeatureCollection",
        "features": features,
        "metadata": metadata,
    }


def fetch_broomfield_stress():
    where_streets = (
        "FUNCTIONAL_CLASS IN ('Local','Connector','Minor Arterial',"
        "'Major Arterial','Primary Arterial','Regional Arterial','Freeway')"
    )
    raw_streets = fetch_arcgis_geojson_pages(
        BROOMFIELD_STREETS_URL,
        where=where_streets,
        out_fields="OBJECTID,FULL_STREETNAME,STREET_NAME,FUNCTIONAL_CLASS",
        order_by="OBJECTID",
    )
    raw_bike_lanes = fetch_arcgis_geojson_pages(
        BROOMFIELD_BIKE_LANES_URL,
        where="Trail_Status = 'Existing Lane'",
        out_fields="ObjectId,Trail_Type,Trail_Status",
        order_by="ObjectId",
    )
    raw_low_stress = fetch_arcgis_geojson_pages(
        BROOMFIELD_LOW_STRESS_URL,
        where="Type = 'On-Street Bike'",
        out_fields="ObjectId,Type",
        order_by="ObjectId",
    )

    normalized = []
    normalized.extend(item for f in raw_streets if (item := normalize_broomfield_street_stress(f)))
    normalized.extend(item for f in raw_bike_lanes if (item := normalize_broomfield_bike_lane(f)))
    normalized.extend(item for f in raw_low_stress if (item := normalize_broomfield_low_stress_onstreet(f)))

    return _build_collection(
        normalized,
        [BROOMFIELD_STREETS_URL, BROOMFIELD_BIKE_LANES_URL, BROOMFIELD_LOW_STRESS_URL],
        label="Broomfield Stress",
    )


def fetch_broomfield_trails():
    features = fetch_arcgis_geojson_pages(BROOMFIELD_TRAILS_URL, where="1=1", out_fields="*", order_by="OBJECTID")
    normalized = [item for feature in features if (item := normalize_broomfield_trail(feature))]
    collection = _build_collection(normalized, [BROOMFIELD_TRAILS_URL], label="Broomfield Trails")
    collection["metadata"]["source_item_id"] = BROOMFIELD_TRAILS_ITEM_ID
    collection["metadata"]["source_url"] = BROOMFIELD_TRAILS_URL
    collection["metadata"]["source_feature_count"] = len(features)
    return collection


def fetch_broomfield_playgrounds():
    raw_sites = fetch_arcgis_geojson_pages(
        BROOMFIELD_PARKS_SITES_URL,
        where="1=1",
        out_fields="OBJECTID,GIS_ID,PLACE_NAME,ADDRESS,SITE_TYPE,AMENITIES",
        order_by="OBJECTID",
    )
    normalized = [item for f in raw_sites if (item := normalize_broomfield_park_playground(f))]
    return _build_collection(
        normalized,
        [BROOMFIELD_PARKS_SITES_URL],
        label="Broomfield Playgrounds",
        validate_lines=False,
    )


def fetch_boulder_county_data(bbox=REGIONAL_QUERY_BBOX):
    raw_streets = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_STREETS_URL,
        where="FEATURETYPECODE IN ('A10','A11','A15','A20','A21','A25','A30','A31','A34','A35','A40','A41','A45')",
        out_fields="OBJECTID,LABELNAME,STREETNAME,FEATURETYPECODE,SPEEDLIMIT,LCOM",
        order_by="OBJECTID",
        bbox=bbox,
    )
    raw_bikelinks = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_BIKELINKS_URL,
        where="1=1",
        out_fields="OBJECTID,BIKELINKSCLASS,LOCATION",
        order_by="OBJECTID",
        bbox=bbox,
    )
    raw_multimodal = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_MULTIMODAL_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,MULTIMODAL_TRAIL_TYPE,TRAIL_SYSTEM,SURFACETYPE,ASSETSTATUS",
        order_by="OBJECTID",
        bbox=bbox,
    )
    raw_regional = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_REGIONAL_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,FEAT_NAME,TRAIL_CATEGORY,PAVETYPE",
        order_by="OBJECTID",
        bbox=bbox,
    )
    raw_pos = fetch_arcgis_geojson_pages(
        BOULDER_COUNTY_POS_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,TRAILNAME,TRAILTYPE,SURFACEMATERIAL,BIKES,ELECTRICBIKE,SegmentStatus",
        order_by="OBJECTID",
        bbox=bbox,
    )

    stress_features = []
    offstreet_features = []

    for f in raw_streets:
        item = normalize_boulder_county_street_blts(f)
        if item:
            stress_features.append(item)

    for f in raw_bikelinks:
        s_item, o_item = normalize_boulder_county_bikelinks(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)

    for layer_name, raw_list in [
        ("PW_Multimodal_Trails", raw_multimodal),
        ("POS_RegionalTrails", raw_regional),
        ("POS_Trails", raw_pos),
    ]:
        for f in raw_list:
            item = normalize_boulder_county_trail(f, layer_name)
            if item:
                offstreet_features.append(item)

    stress_collection = _build_collection(
        stress_features,
        [BOULDER_COUNTY_STREETS_URL, BOULDER_COUNTY_BIKELINKS_URL],
        label="Boulder County Stress & BikeLinks",
    )
    offstreet_collection = _build_collection(
        offstreet_features,
        [
            BOULDER_COUNTY_BIKELINKS_URL,
            BOULDER_COUNTY_MULTIMODAL_TRAILS_URL,
            BOULDER_COUNTY_REGIONAL_TRAILS_URL,
            BOULDER_COUNTY_POS_TRAILS_URL,
        ],
        label="Boulder County Trails & Multi-Use Paths",
    )
    return stress_collection, offstreet_collection


def fetch_drcog_data(bbox=REGIONAL_QUERY_BBOX):
    raw_features = fetch_arcgis_geojson_pages(
        DRCOG_BIKE_INVENTORY_URL,
        where="status = 'EXISTING'",
        out_fields="objectid,fac_type,status,name,alt_name,surface,on_off",
        order_by="objectid",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_features:
        s_item, o_item = normalize_drcog_facility(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)

    # Fold DRCOG Regional High Injury Network into regional stress (priority 28)
    raw_hin = fetch_arcgis_geojson_pages(
        DRCOG_HIN_URL,
        where="1=1",
        out_fields="OBJECTID,NAME,HWYNAME,CRIT_COR",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    for f in raw_hin:
        item = normalize_drcog_hin(f)
        if item:
            stress_features.append(item)

    stress_collection = _build_collection(
        stress_features,
        [DRCOG_BIKE_INVENTORY_URL, DRCOG_HIN_URL],
        label="DRCOG On-Street Bicycle Facilities & High Injury Network",
    )
    offstreet_collection = _build_collection(
        offstreet_features,
        [DRCOG_BIKE_INVENTORY_URL],
        label="DRCOG Off-Street Bicycle Facilities",
    )
    return stress_collection, offstreet_collection


def fetch_drcog_traffic_signals(bbox=REGIONAL_QUERY_BBOX):
    raw_signals = fetch_arcgis_geojson_pages(
        DRCOG_TRAFFIC_SIGNALS_URL,
        where="1=1",
        out_fields="OBJECTID,DRCOGID,Agency,County,MajorSt,MinorSt",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    normalized = [item for f in raw_signals if (item := normalize_drcog_traffic_signal(f))]
    return _build_collection(
        normalized,
        [DRCOG_TRAFFIC_SIGNALS_URL],
        label="DRCOG Traffic Signals",
        validate_lines=False,
    )


def fetch_denver_data(bbox=REGIONAL_QUERY_BBOX):
    raw_bikes = fetch_arcgis_geojson_pages(
        DENVER_BIKE_FACILITIES_URL,
        where="FACILITY_TYPE_EXISTING IS NOT NULL AND FACILITY_TYPE_EXISTING <> 'None'",
        out_fields="OBJECTID,STREET_NAME,STATUS,FACILITY_TYPE_EXISTING,VERTICAL_ELEMENT_TYPE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_streets = fetch_arcgis_geojson_pages(
        DENVER_STREETS_URL,
        where="VOLCLASS IS NOT NULL AND VOLCLASS <> 'OUTSIDECCD'",
        out_fields="OBJECTID,FULLNAME,NAME,VOLCLASS,FUNCLASS,SPEEDLIMIT",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_hin = fetch_arcgis_geojson_pages(
        DENVER_HIN_URL,
        where="1=1",
        out_fields="OBJECTID,StreetName,Tier",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_park_trails = fetch_arcgis_geojson_pages(
        DENVER_PARK_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,TRAIL_NAME,LOCATION,TYPE_CLASS,SURFACE_TYPE,WIDTH_FT,PRIMARY_USE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_unpaved = fetch_arcgis_geojson_pages(
        DENVER_UNPAVED_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_playgrounds = fetch_arcgis_geojson_pages(
        DENVER_PLAYGROUNDS_URL,
        where="1=1",
        out_fields="OBJECTID,LOCATION,SURFACE_TYPE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )

    stress_features = []
    offstreet_features = []
    for f in raw_bikes:
        s_item, o_item = normalize_denver_bike_facility(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    for f in raw_hin:
        if item := normalize_denver_hin(f):
            stress_features.append(item)
    for f in raw_streets:
        if item := normalize_denver_street_stress(f):
            stress_features.append(item)
    for f in raw_park_trails:
        if item := normalize_denver_park_trail(f):
            offstreet_features.append(item)
    for f in raw_unpaved:
        if item := normalize_denver_unpaved_trail(f):
            offstreet_features.append(item)
    playgrounds = [item for f in raw_playgrounds if (item := normalize_denver_playground(f))]

    return (
        _build_collection(
            stress_features,
            [DENVER_BIKE_FACILITIES_URL, DENVER_HIN_URL, DENVER_STREETS_URL],
            label="Denver Bike Facilities, HIN & Streets",
        ),
        _build_collection(
            offstreet_features,
            [DENVER_BIKE_FACILITIES_URL, DENVER_PARK_TRAILS_URL, DENVER_UNPAVED_TRAILS_URL],
            label="Denver Park & Unpaved Trails",
        ),
        _build_collection(
            playgrounds,
            [DENVER_PLAYGROUNDS_URL],
            label="Denver Playgrounds",
            validate_lines=False,
        ),
    )


def fetch_westminster_data(bbox=REGIONAL_QUERY_BBOX):
    raw_lanes = fetch_arcgis_geojson_pages(
        WESTMINSTER_BIKE_LANES_URL,
        where="1=1",
        out_fields="OBJECTID,Name,FacilityType",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_streets = fetch_arcgis_geojson_pages(
        WESTMINSTER_STREETS_URL,
        where="CLASSIFICATION IN (1,2,3,4,6)",
        out_fields="OBJECTID,STREETNAME,CLASSIFICATION,SPEEDLIMIT",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_trails = fetch_arcgis_geojson_pages(
        WESTMINSTER_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,TrailName,TrailWidth,TrailSurface,Bike",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_playgrounds = fetch_arcgis_geojson_pages(
        WESTMINSTER_PLAYGROUNDS_URL,
        where="1=1",
        out_fields="OBJECTID,PARK_NAME,PARK_LABEL",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )

    stress_features = [item for f in raw_lanes if (item := normalize_westminster_bike_lane(f))]
    stress_features.extend(item for f in raw_streets if (item := normalize_westminster_street_stress(f)))
    offstreet_features = [item for f in raw_trails if (item := normalize_westminster_trail(f))]
    playgrounds = [item for f in raw_playgrounds if (item := normalize_westminster_playground(f))]

    return (
        _build_collection(
            stress_features,
            [WESTMINSTER_BIKE_LANES_URL, WESTMINSTER_STREETS_URL],
            label="Westminster Bike Lanes & Streets",
        ),
        _build_collection(
            offstreet_features,
            [WESTMINSTER_TRAILS_URL],
            label="Westminster City Trails",
        ),
        _build_collection(
            playgrounds,
            [WESTMINSTER_PLAYGROUNDS_URL],
            label="Westminster Playgrounds",
            validate_lines=False,
        ),
    )


def fetch_arvada_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        ARVADA_TRAILS_URL,
        where="1=1",
        out_fields="FID,NAME,TYPE,SURFACE,STREET,STATUS",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_local = fetch_arcgis_geojson_pages(
        ARVADA_LOCAL_TRAILS_URL,
        where="1=1",
        out_fields="FID,NAME,TYPE,SURFACE,STREET,PROPOSED",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_streets = fetch_arcgis_geojson_pages(
        ARVADA_STREETS_URL,
        where="1=1",
        out_fields="FID,STREET_NAM,FEANME,CLASS_DESC,SPEEDLIMIT",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )

    stress_features = []
    offstreet_features = []
    for f in raw_trails:
        s_item, o_item = normalize_arvada_trail(f, "Arvada_Trails")
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    for f in raw_local:
        s_item, o_item = normalize_arvada_trail(f, "Arvada_LocalTrails")
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    for f in raw_streets:
        if item := normalize_arvada_street_stress(f):
            stress_features.append(item)

    return (
        _build_collection(
            stress_features,
            [ARVADA_TRAILS_URL, ARVADA_STREETS_URL],
            label="Arvada Bike Routes & Streets",
        ),
        _build_collection(
            offstreet_features,
            [ARVADA_TRAILS_URL, ARVADA_LOCAL_TRAILS_URL],
            label="Arvada Trails",
        ),
    )


def fetch_lakewood_data(bbox=REGIONAL_QUERY_BBOX):
    raw_onstreet = fetch_arcgis_geojson_pages(
        LAKEWOOD_ONSTREET_URL,
        where="1=1",
        out_fields="OBJECTID,RoadName,BikeFacilityType",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_trails = fetch_arcgis_geojson_pages(
        LAKEWOOD_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,TrailName,Surface,Bike,EBike",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_regional = fetch_arcgis_geojson_pages(
        LAKEWOOD_REGIONAL_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,Name",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_wr = fetch_arcgis_geojson_pages(
        WHEAT_RIDGE_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID_1,name,name_1,surface,type",
        order_by="OBJECTID_1",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )

    stress_features = [item for f in raw_onstreet if (item := normalize_lakewood_onstreet(f))]
    offstreet_features = [item for f in raw_trails if (item := normalize_lakewood_trail(f, "Lakewood_Trails"))]
    offstreet_features.extend(
        item for f in raw_regional if (item := normalize_lakewood_trail(f, "Lakewood_RegionalTrails"))
    )
    offstreet_features.extend(item for f in raw_wr if (item := normalize_wheat_ridge_trail(f)))

    return (
        _build_collection(
            stress_features,
            [LAKEWOOD_ONSTREET_URL],
            label="Lakewood On-Street Bike Facilities",
        ),
        _build_collection(
            offstreet_features,
            [LAKEWOOD_TRAILS_URL, LAKEWOOD_REGIONAL_TRAILS_URL, WHEAT_RIDGE_TRAILS_URL],
            label="Lakewood & Wheat Ridge Trails",
        ),
    )


def fetch_erie_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        ERIE_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,NAME,WIDTH,SURFTYPE,TRAIL_TYPE_ER,TRAILSTATUS_ER",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_streets = fetch_arcgis_geojson_pages(
        ERIE_STREETS_URL,
        where="1=1",
        out_fields="OBJECTID,street,STREETNAME,ERIEFUNCLASS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_trails:
        s_item, o_item = normalize_erie_trail(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    for f in raw_streets:
        if item := normalize_erie_street_stress(f):
            stress_features.append(item)

    return (
        _build_collection(
            stress_features,
            [ERIE_TRAILS_URL, ERIE_STREETS_URL],
            label="Erie Bike Lanes & Streets",
        ),
        _build_collection(
            offstreet_features,
            [ERIE_TRAILS_URL],
            label="Erie Trails",
        ),
    )


def fetch_jeffco_data(bbox=REGIONAL_QUERY_BBOX):
    raw_bike = fetch_arcgis_geojson_pages(
        JEFFCO_BIKE_NETWORK_URL,
        where="STATUS = 'EXISTING'",
        out_fields="OBJECTID,STATUS,FACILITY_TYPE,FACILITY_DETAIL,STREET_SPEED_LIMIT,CORRIDOR,BIKEWAY_NAME,SURFACE_TYPE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_os = fetch_arcgis_geojson_pages(
        JEFFCO_OPEN_SPACE_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,TRAIL_NAME,PARK_NAME,USE_TYPE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )

    stress_features = []
    offstreet_features = []
    for f in raw_bike:
        s_item, o_item = normalize_jeffco_bike_network(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    for f in raw_os:
        if item := normalize_jeffco_open_space_trail(f):
            offstreet_features.append(item)

    street_urls = []
    # Layers 1..6: Parkway, Principal Art, Minor Art, Major Coll, Collector, Residential (skip 0=Freeway)
    for layer_id in (1, 2, 3, 4, 5, 6):
        layer_url = f"{JEFFCO_STREET_CLASS_BASE_URL}/{layer_id}/query"
        street_urls.append(layer_url)
        raw_cls = fetch_arcgis_geojson_pages(
            layer_url,
            where="1=1",
            out_fields="OBJECTID,STREET_NAME",
            order_by="OBJECTID",
            bbox=bbox,
            page_size=2000,
            geometry_precision=6,
        )
        for f in raw_cls:
            if item := normalize_jeffco_street_class(f, layer_id):
                stress_features.append(item)

    return (
        _build_collection(
            stress_features,
            [JEFFCO_BIKE_NETWORK_URL, *street_urls],
            label="Jefferson County Bike Network & Street Classifications",
        ),
        _build_collection(
            offstreet_features,
            [JEFFCO_BIKE_NETWORK_URL, JEFFCO_OPEN_SPACE_TRAILS_URL],
            label="Jefferson County Paths & Open Space Trails",
        ),
    )


def normalize_adams_county_bike_route(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    lts = _parse_int_safe(properties.get("LTS"), default=0)
    speed = _parse_speed_mph(properties.get("SPEED"), default=0)
    fc = str(properties.get("New_FC_202") or "").strip().lower()
    if lts in (1, 2):
        stress = "Low"
    elif lts == 3:
        stress = "Medium"
    elif lts >= 4:
        stress = "High"
    elif speed >= 40 or "arterial" in fc:
        stress = "High"
    elif speed >= 30 or "collector" in fc:
        stress = "Medium"
    else:
        stress = "Low"
    name = _title_case_trail_name(properties.get("ROUTENAME")) or "Adams County Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "adams_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "AdamsCounty_BikeRoutes",
            "LTS_RAW": lts,
        },
    }


def normalize_adams_county_playground(feature):
    properties = feature.get("properties") or {}
    if str(properties.get("Playgrounds") or "").strip().lower() != "yes":
        return None
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    park_name = str(properties.get("Name") or "").strip()
    if not park_name:
        return None
    name = park_name if "playground" in park_name.lower() else f"{park_name} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("OBJECTID"),
            "PROPNAME": park_name,
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "ADDRESS": str(properties.get("StAddress") or "").strip(),
            "SOURCE_REGION": "adams_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY,
            "SOURCE_LAYER": "AdamsCounty_Parks",
        },
    }


def fetch_adams_county_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        ADAMS_COUNTY_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,NAME,CORRIDOR,SURFACE,TYPE,STATUS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_roads = fetch_arcgis_geojson_pages(
        ADAMS_COUNTY_ROADS_URL,
        where="1=1",
        out_fields="OBJECTID,FULLSTREETNAME,STREETNAME,ROAD_CLASS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_bike_routes = fetch_arcgis_geojson_pages(
        ADAMS_COUNTY_BIKE_ROUTES_URL,
        where="1=1",
        out_fields="FID,ROUTENAME,New_FC_202,LTS,SPEED",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_parks = fetch_arcgis_geojson_pages(
        ADAMS_COUNTY_PARKS_URL,
        where="Playgrounds = 'Yes'",
        out_fields="OBJECTID,Name,Playgrounds,StAddress",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    stress_features = [item for f in raw_bike_routes if (item := normalize_adams_county_bike_route(f))]
    stress_features.extend(item for f in raw_roads if (item := normalize_adams_county_road(f)))
    offstreet_features = [item for f in raw_trails if (item := normalize_adams_county_trail(f))]
    playgrounds = [item for f in raw_parks if (item := normalize_adams_county_playground(f))]

    return (
        _build_collection(
            stress_features,
            [ADAMS_COUNTY_BIKE_ROUTES_URL, ADAMS_COUNTY_ROADS_URL],
            label="Adams County Bike Routes & Roads",
        ),
        _build_collection(
            offstreet_features,
            [ADAMS_COUNTY_TRAILS_URL],
            label="Adams County Trails",
        ),
        _build_collection(
            playgrounds,
            [ADAMS_COUNTY_PARKS_URL],
            label="Adams County Park Playgrounds",
            validate_lines=False,
        ),
    )


def fetch_littleton_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        LITTLETON_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,NAME,SURFTYPE,TRAIL_FUNCTION",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_streets = fetch_arcgis_geojson_pages(
        LITTLETON_STREETS_URL,
        where="1=1",
        out_fields="OBJECTID,FULLNAME,ROADCLASS,SPEEDLIMIT,NUMLANES,ADT,PRIBIKE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = [item for f in raw_streets if (item := normalize_littleton_street(f))]
    offstreet_features = [item for f in raw_trails if (item := normalize_littleton_trail(f))]
    return (
        _build_collection(
            stress_features,
            [LITTLETON_STREETS_URL],
            label="Littleton Streets & Primary Bike Routes",
        ),
        _build_collection(
            offstreet_features,
            [LITTLETON_TRAILS_URL],
            label="Littleton Trails & Paths",
        ),
    )


def fetch_englewood_data(bbox=REGIONAL_QUERY_BBOX):
    raw_bike_routes = fetch_arcgis_geojson_pages(
        ENGLEWOOD_BIKE_ROUTES_URL,
        where="STATUS = 'Existing'",
        out_fields="OBJECTID,Street_nam,NAME,Type,Layer,STATUS,Purpose",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_trails = fetch_arcgis_geojson_pages(
        ENGLEWOOD_TRAILS_URL,
        where="STATUS = 'Existing'",
        out_fields="OBJECTID_1,TRAIL_NAME,TYPE,STATUS,SURFACE,USAGE",
        order_by="OBJECTID_1",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_roads = fetch_arcgis_geojson_pages(
        ENGLEWOOD_ROADS_URL,
        where="1=1",
        out_fields="OBJECTID,FULL_NAME,NEW_CLASS,STATUS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_bike_routes:
        s_item, o_item = normalize_englewood_bike_route(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    for f in raw_trails:
        s_item, o_item = normalize_englewood_trail(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    for f in raw_roads:
        if item := normalize_englewood_road(f):
            stress_features.append(item)

    return (
        _build_collection(
            stress_features,
            [ENGLEWOOD_BIKE_ROUTES_URL, ENGLEWOOD_TRAILS_URL, ENGLEWOOD_ROADS_URL],
            label="Englewood Bike Routes & Roads",
        ),
        _build_collection(
            offstreet_features,
            [ENGLEWOOD_BIKE_ROUTES_URL, ENGLEWOOD_TRAILS_URL],
            label="Englewood Trails & Off-Street Paths",
        ),
    )


def fetch_sheridan_data(bbox=REGIONAL_QUERY_BBOX):
    raw_facilities = fetch_arcgis_geojson_pages(
        SHERIDAN_BIKE_FACILITIES_URL,
        where="1=1",
        out_fields="FID,TRAIL_NAME,STATUS,SURFACE,USAGE",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_facilities:
        s_item, o_item = normalize_sheridan_bike_facility(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)

    return (
        _build_collection(
            stress_features,
            [SHERIDAN_BIKE_FACILITIES_URL],
            label="Sheridan On-Street Bike Facilities",
        ),
        _build_collection(
            offstreet_features,
            [SHERIDAN_BIKE_FACILITIES_URL],
            label="Sheridan Trails",
        ),
    )


def fetch_greenwood_village_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        GREENWOOD_VILLAGE_TRAILS_URL,
        where="FEATURE_STATUS = 'Existing'",
        out_fields="OBJECTID,NAME,TRAIL_TYPE,SURFACE_TYPE,FEATURE_STATUS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_playgrounds = fetch_arcgis_geojson_pages(
        GREENWOOD_VILLAGE_PLAYGROUNDS_URL,
        where="1=1",
        out_fields="OBJECTID,PARK_NAME,DESCRIPTION",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_trails:
        s_item, o_item = normalize_greenwood_village_trail(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    playgrounds = [item for f in raw_playgrounds if (item := normalize_greenwood_village_playground(f))]

    return (
        _build_collection(
            stress_features,
            [GREENWOOD_VILLAGE_TRAILS_URL],
            label="Greenwood Village Bike Lanes",
        ),
        _build_collection(
            offstreet_features,
            [GREENWOOD_VILLAGE_TRAILS_URL],
            label="Greenwood Village Trails & Sidewalks",
        ),
        _build_collection(
            playgrounds,
            [GREENWOOD_VILLAGE_PLAYGROUNDS_URL],
            label="Greenwood Village Playgrounds",
            validate_lines=False,
        ),
    )


def fetch_centennial_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        CENTENNIAL_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID_1,NAME,Use_,Type,Surface,Width",
        order_by="OBJECTID_1",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_streets = fetch_arcgis_geojson_pages(
        CENTENNIAL_STREETS_URL,
        where="1=1",
        out_fields="OBJECTID,FULLNAME,ENGINEER,LANES,SPEEDLIMIT,STATUS,RoadUse",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_trails:
        s_item, o_item = normalize_centennial_trail(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    for f in raw_streets:
        if item := normalize_centennial_street(f):
            stress_features.append(item)

    return (
        _build_collection(
            stress_features,
            [CENTENNIAL_TRAILS_URL, CENTENNIAL_STREETS_URL],
            label="Centennial Bike Lanes & Streets",
        ),
        _build_collection(
            offstreet_features,
            [CENTENNIAL_TRAILS_URL],
            label="Centennial Trails & Bike Paths",
        ),
    )


def fetch_ssprd_data(bbox=REGIONAL_QUERY_BBOX):
    raw_major = fetch_arcgis_geojson_pages(
        SSPRD_MAJOR_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,Name",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_inv = fetch_arcgis_geojson_pages(
        SSPRD_TRAILS_INVENTORY_URL,
        where="1=1",
        out_fields="OBJECTID,Park_Name,Trail_Classification,Location,Surface",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_parks = fetch_arcgis_geojson_pages(
        SSPRD_PARKS_URL,
        where="1=1",
        out_fields="FID,GIS_ID,Park_Name",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    park_names_by_gis_id = {}
    for park in raw_parks:
        props = park.get("properties") or {}
        gid = str(props.get("GIS_ID") or "").strip()
        pname = str(props.get("Park_Name") or "").strip()
        if gid and pname:
            park_names_by_gis_id[gid] = pname

    raw_playgrounds = fetch_arcgis_geojson_pages(
        SSPRD_PLAYGROUNDS_URL,
        where="Is_Playground_There = 'Yes'",
        out_fields="OBJECTID,GIS_ID,Park_Name,Age_2to5,Age_5to12,Is_Playground_There",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    offstreet_features = [item for f in raw_major if (item := normalize_ssprd_major_trail(f))]
    offstreet_features.extend(item for f in raw_inv if (item := normalize_ssprd_trail_inventory(f)))
    playgrounds = [
        item for f in raw_playgrounds if (item := normalize_ssprd_playground(f, park_names_by_gis_id))
    ]
    return (
        _build_collection(
            offstreet_features,
            [SSPRD_MAJOR_TRAILS_URL, SSPRD_TRAILS_INVENTORY_URL],
            label="South Suburban Parks & Recreation Trails",
        ),
        _build_collection(
            playgrounds,
            [SSPRD_PLAYGROUNDS_URL, SSPRD_PARKS_URL],
            label="South Suburban Parks & Recreation Playgrounds",
            validate_lines=False,
        ),
    )


def fetch_arapahoe_county_data(bbox=REGIONAL_QUERY_BBOX):
    raw_streets = fetch_arcgis_geojson_pages(
        ARAPAHOE_COUNTY_STREETS_URL,
        where="1=1",
        out_fields="OBJECTID,FULL_NAME,CLASSIFICATION,ROW_CITY",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    stress_features = [item for f in raw_streets if (item := normalize_arapahoe_county_street(f))]
    return _build_collection(
        stress_features,
        [ARAPAHOE_COUNTY_STREETS_URL],
        label="Arapahoe County Street Centerlines",
    )


def fetch_douglas_county_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        DOUGLAS_COUNTY_TRAILS_URL,
        where="STATUS = 'EXISTING'",
        out_fields="OBJECTID,NAME,STATUS,SOURCE,DESCRIPTIO,MAINTAIN",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_playgrounds = fetch_arcgis_geojson_pages(
        DOUGLAS_COUNTY_PLAYGROUNDS_URL,
        where="1=1",
        out_fields="OBJECTID,Park,DC_Park_Name,DC_Playground_Name,ADA",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    offstreet_features = [item for f in raw_trails if (item := normalize_douglas_county_trail(f))]
    playgrounds = [item for f in raw_playgrounds if (item := normalize_douglas_county_playground(f))]
    return (
        _build_collection(
            offstreet_features,
            [DOUGLAS_COUNTY_TRAILS_URL],
            label="Douglas County Trails",
        ),
        _build_collection(
            playgrounds,
            [DOUGLAS_COUNTY_PLAYGROUNDS_URL],
            label="Douglas County Playgrounds",
            validate_lines=False,
        ),
    )


# --- Sync Orchestrators ---

def sync_boulder(backend_dir, replaced_regions):
    for filename, url in BOULDER_DATASETS.items():
        data = request_json(url)
        if not data.get("features"):
            raise ValueError(f"{filename} returned no features")
        data = slim_boulder_dataset(filename, data)
        atomic_json_write(os.path.join(backend_dir, filename), data)
        if filename in ["boulder_bike_stress_data.json", "boulder_bike_offstreet_data.json"]:
            replaced_regions.add("boulder")
        print(f"Saved {filename} ({len(data['features'])} features)")


def sync_broomfield(backend_dir, replaced_regions):
    trails_data = fetch_broomfield_trails()
    atomic_json_write(os.path.join(backend_dir, BROOMFIELD_TRAILS_CACHE), trails_data)
    replaced_regions.add("broomfield")
    print(f"Saved {BROOMFIELD_TRAILS_CACHE} ({len(trails_data['features'])} features)")

    stress_data = fetch_broomfield_stress()
    atomic_json_write(os.path.join(backend_dir, BROOMFIELD_STRESS_CACHE), stress_data)
    replaced_regions.add("broomfield")
    print(f"Saved {BROOMFIELD_STRESS_CACHE} ({len(stress_data['features'])} features)")

    playgrounds_data = fetch_broomfield_playgrounds()
    atomic_json_write(os.path.join(backend_dir, BROOMFIELD_PLAYGROUNDS_CACHE), playgrounds_data)
    print(f"Saved {BROOMFIELD_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} features)")


def sync_boulder_county(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_boulder_county_data()
    atomic_json_write(os.path.join(backend_dir, BOULDER_COUNTY_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, BOULDER_COUNTY_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {BOULDER_COUNTY_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {BOULDER_COUNTY_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_drcog(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_drcog_data()
    atomic_json_write(os.path.join(backend_dir, DRCOG_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, DRCOG_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {DRCOG_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {DRCOG_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")

    counts_data = fetch_drcog_bike_counts()
    atomic_json_write(os.path.join(backend_dir, DRCOG_BIKE_COUNTS_CACHE), counts_data)
    print(f"Saved {DRCOG_BIKE_COUNTS_CACHE} ({len(counts_data['features'])} stations)")

    corridors_data = fetch_drcog_active_corridors()
    atomic_json_write(os.path.join(backend_dir, DRCOG_ACTIVE_CORRIDORS_CACHE), corridors_data)
    print(f"Saved {DRCOG_ACTIVE_CORRIDORS_CACHE} ({len(corridors_data['features'])} features)")

    signals_data = fetch_drcog_traffic_signals()
    atomic_json_write(os.path.join(backend_dir, DRCOG_TRAFFIC_SIGNALS_CACHE), signals_data)
    print(f"Saved {DRCOG_TRAFFIC_SIGNALS_CACHE} ({len(signals_data['features'])} signals)")


def sync_denver(backend_dir, replaced_regions):
    stress_data, offstreet_data, playgrounds_data = fetch_denver_data()
    atomic_json_write(os.path.join(backend_dir, DENVER_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, DENVER_OFFSTREET_CACHE), offstreet_data)
    atomic_json_write(os.path.join(backend_dir, DENVER_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {DENVER_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {DENVER_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")
    print(f"Saved {DENVER_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


def sync_westminster(backend_dir, replaced_regions):
    stress_data, offstreet_data, playgrounds_data = fetch_westminster_data()
    atomic_json_write(os.path.join(backend_dir, WESTMINSTER_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, WESTMINSTER_OFFSTREET_CACHE), offstreet_data)
    atomic_json_write(os.path.join(backend_dir, WESTMINSTER_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {WESTMINSTER_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {WESTMINSTER_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")
    print(f"Saved {WESTMINSTER_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


def sync_arvada(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_arvada_data()
    atomic_json_write(os.path.join(backend_dir, ARVADA_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, ARVADA_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {ARVADA_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {ARVADA_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_lakewood(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_lakewood_data()
    atomic_json_write(os.path.join(backend_dir, LAKEWOOD_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, LAKEWOOD_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {LAKEWOOD_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {LAKEWOOD_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_erie(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_erie_data()
    atomic_json_write(os.path.join(backend_dir, ERIE_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, ERIE_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {ERIE_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {ERIE_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_jeffco(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_jeffco_data()
    atomic_json_write(os.path.join(backend_dir, JEFFCO_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, JEFFCO_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {JEFFCO_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {JEFFCO_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_adams_county(backend_dir, replaced_regions):
    stress_data, offstreet_data, playgrounds_data = fetch_adams_county_data()
    atomic_json_write(os.path.join(backend_dir, ADAMS_COUNTY_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, ADAMS_COUNTY_OFFSTREET_CACHE), offstreet_data)
    atomic_json_write(os.path.join(backend_dir, ADAMS_COUNTY_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {ADAMS_COUNTY_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {ADAMS_COUNTY_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")
    print(f"Saved {ADAMS_COUNTY_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


def sync_littleton(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_littleton_data()
    atomic_json_write(os.path.join(backend_dir, LITTLETON_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, LITTLETON_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {LITTLETON_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {LITTLETON_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_englewood(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_englewood_data()
    atomic_json_write(os.path.join(backend_dir, ENGLEWOOD_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, ENGLEWOOD_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {ENGLEWOOD_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {ENGLEWOOD_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_sheridan(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_sheridan_data()
    atomic_json_write(os.path.join(backend_dir, SHERIDAN_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, SHERIDAN_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {SHERIDAN_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {SHERIDAN_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_greenwood_village(backend_dir, replaced_regions):
    stress_data, offstreet_data, playgrounds_data = fetch_greenwood_village_data()
    atomic_json_write(os.path.join(backend_dir, GREENWOOD_VILLAGE_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, GREENWOOD_VILLAGE_OFFSTREET_CACHE), offstreet_data)
    atomic_json_write(os.path.join(backend_dir, GREENWOOD_VILLAGE_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {GREENWOOD_VILLAGE_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {GREENWOOD_VILLAGE_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")
    print(f"Saved {GREENWOOD_VILLAGE_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


def sync_centennial(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_centennial_data()
    atomic_json_write(os.path.join(backend_dir, CENTENNIAL_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, CENTENNIAL_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {CENTENNIAL_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {CENTENNIAL_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


def sync_ssprd(backend_dir, replaced_regions):
    offstreet_data, playgrounds_data = fetch_ssprd_data()
    atomic_json_write(os.path.join(backend_dir, SSPRD_OFFSTREET_CACHE), offstreet_data)
    atomic_json_write(os.path.join(backend_dir, SSPRD_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {SSPRD_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")
    print(f"Saved {SSPRD_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


def sync_arapahoe_county(backend_dir, replaced_regions):
    stress_data = fetch_arapahoe_county_data()
    atomic_json_write(os.path.join(backend_dir, ARAPAHOE_COUNTY_STRESS_CACHE), stress_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {ARAPAHOE_COUNTY_STRESS_CACHE} ({len(stress_data['features'])} features)")


def sync_douglas_county(backend_dir, replaced_regions):
    offstreet_data, playgrounds_data = fetch_douglas_county_data()
    atomic_json_write(os.path.join(backend_dir, DOUGLAS_COUNTY_OFFSTREET_CACHE), offstreet_data)
    atomic_json_write(os.path.join(backend_dir, DOUGLAS_COUNTY_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {DOUGLAS_COUNTY_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")
    print(f"Saved {DOUGLAS_COUNTY_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


def _parse_width_ft(raw_val):
    if raw_val is None:
        return None
    if isinstance(raw_val, (int, float)):
        v = float(raw_val)
        return round(v, 1) if 1.0 <= v <= 60.0 else None
    m = re.search(r"(\d+(?:\.\d+)?)", str(raw_val))
    if not m:
        return None
    v = float(m.group(1))
    return round(v, 1) if 1.0 <= v <= 60.0 else None


# --- City of Aurora Normalizers & Fetcher (City tier: priority 10 / Streets 15) ---


def normalize_aurora_bike_lane(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status and status != "existing":
        return None
    raw_type = str(properties.get("TYPE") or "").strip().lower()
    if raw_type == "separated":
        fac = "Protected Bike Lane"
        stress = "Low"
    else:
        fac = "On-Street Bike Lane"
        stress = "None"
    name = _title_case_trail_name(properties.get("STREET_NAME")) or "Aurora Bike Lane"
    props = {
        "BIKESTRESS": stress,
        "FACILITYTYPE": fac,
        "STREETNAME": name,
        "NAME": name,
        "SOURCE_REGION": "aurora",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Aurora_BikeLanes",
    }
    w = _parse_width_ft(properties.get("LANE_WIDTH"))
    if w is not None:
        props["WIDTH_FT"] = w
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": props,
    }


def normalize_aurora_bike_route(feature, *, is_sharrow=False):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status and status != "existing":
        return None
    name = _title_case_trail_name(properties.get("STREET_NAME")) or "Aurora Bike Route"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": "Medium" if is_sharrow else "Low",
            "FACILITYTYPE": "Designated Bike Route",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "aurora",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Aurora_Sharrows" if is_sharrow else "Aurora_BikeRoutes",
        },
    }


def normalize_aurora_street(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("ROAD_STATUS") or "").strip().lower()
    if status and status != "built":
        return None
    cls = _parse_int_safe(properties.get("CLASSIFICATION"), default=-1)
    if cls in (5, 7, 8, 9):  # Private, Parking Lot, Alleys
        return None
    speed = _parse_speed_mph(properties.get("SPEED"), default=0)
    hwy = str(properties.get("HIGHWAY_TYPE") or "").strip()
    if hwy or cls in (1, 2, 6) or speed >= 40:
        stress = "High"
    elif cls == 3 or speed >= 30:
        stress = "Medium"
    elif cls == 4 or (0 < speed <= 25):
        stress = "Low"
    else:
        return None
    name = _title_case_trail_name(properties.get("STREET_NAME")) or "Aurora Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "aurora",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Aurora_Streets",
        },
    }


def normalize_aurora_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status and status != "existing":
        return None
    raw_type = str(properties.get("TYPE") or "").strip().upper()
    cat = str(properties.get("CATEGORY") or "").strip().upper()
    if raw_type == "STREET" or "ON-STREET" in cat:
        return None
    surf = str(properties.get("SURFACE") or "").strip().upper()
    name = _title_case_trail_name(properties.get("NAME")) or "Aurora Trail"
    props = {
        "BICYCLES": "Yes",
        "EBIKE": "Yes",
        "NAME": name,
        "SOURCE_REGION": "aurora",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Aurora_Trails",
    }
    if raw_type == "SDWLK" or "SDWLK" in cat:
        props["FACILITYTYPE"] = "Sidewalk"
        props["SOURCE_TRAIL_TYPE"] = "detached sidewalk"
        props["COMFORT_CLASS"] = "hard_surface"
    elif surf == "SOFT":
        props["FACILITYTYPE"] = "Soft Surface Trail"
        props["COMFORT_CLASS"] = "soft_surface"
    else:
        props["FACILITYTYPE"] = "Multi-Use Path"
        props["COMFORT_CLASS"] = "hard_surface"
    w = _parse_width_ft(properties.get("WIDTH"))
    if w is not None:
        props["WIDTH_FT"] = w
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": props,
    }


def normalize_aurora_playground(feature):
    properties = feature.get("properties") or {}
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    site_name = str(properties.get("SITE_NAME") or "").strip()
    if not site_name:
        return None
    name = site_name if "playground" in site_name.lower() else f"{site_name} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("OBJECTID"),
            "PROPNAME": site_name,
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "PLAYGROUND_SUBTYPE": str(properties.get("SUBTYPE") or "").strip(),
            "SOURCE_REGION": "aurora",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Aurora_Playgrounds",
        },
    }


def fetch_aurora_data(bbox=REGIONAL_QUERY_BBOX):
    raw_lanes = fetch_arcgis_geojson_pages(
        AURORA_BIKE_LANES_URL,
        where="STATUS = 'Existing'",
        out_fields="OBJECTID,TYPE,STREET_NAME,STATUS,LANE_WIDTH",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_sharrows = fetch_arcgis_geojson_pages(
        AURORA_SHARROWS_URL,
        where="STATUS = 'EXISTING'",
        out_fields="OBJECTID,STREET_NAME,BETWEEN_STREETS,STATUS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_routes = fetch_arcgis_geojson_pages(
        AURORA_BIKE_ROUTES_URL,
        where="STATUS = 'EXISTING'",
        out_fields="OBJECTID,STREET_NAME,BETWEEN_STREETS,STATUS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_streets = fetch_arcgis_geojson_pages(
        AURORA_STREETS_URL,
        where="ROAD_STATUS = 'BUILT'",
        out_fields="OBJECTID,STREET_NAME,CLASSIFICATION,SPEED,ROAD_STATUS,HIGHWAY_TYPE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_trails = fetch_arcgis_geojson_pages(
        AURORA_TRAILS_URL,
        where="STATUS = 'EXISTING'",
        out_fields="OBJECTID,NAME,WIDTH,SURFACE,HIERARCHY,TYPE,SUBTYPE,CATEGORY,STATUS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_playgrounds = fetch_arcgis_geojson_pages(
        AURORA_PLAYGROUNDS_URL,
        where="1=1",
        out_fields="OBJECTID,SITE_NAME,SUBTYPE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )

    stress_features = [item for f in raw_lanes if (item := normalize_aurora_bike_lane(f))]
    stress_features.extend(item for f in raw_routes if (item := normalize_aurora_bike_route(f, is_sharrow=False)))
    stress_features.extend(item for f in raw_sharrows if (item := normalize_aurora_bike_route(f, is_sharrow=True)))
    stress_features.extend(item for f in raw_streets if (item := normalize_aurora_street(f)))
    offstreet_features = [item for f in raw_trails if (item := normalize_aurora_trail(f))]
    playgrounds = [item for f in raw_playgrounds if (item := normalize_aurora_playground(f))]

    return (
        _build_collection(
            stress_features,
            [AURORA_BIKE_LANES_URL, AURORA_BIKE_ROUTES_URL, AURORA_SHARROWS_URL, AURORA_STREETS_URL],
            label="Aurora Bike Lanes, Routes & Streets",
        ),
        _build_collection(
            offstreet_features,
            [AURORA_TRAILS_URL],
            label="Aurora Trails",
        ),
        _build_collection(
            playgrounds,
            [AURORA_PLAYGROUNDS_URL],
            label="Aurora Playgrounds",
            validate_lines=False,
        ),
    )


def sync_aurora(backend_dir, replaced_regions):
    stress_data, offstreet_data, playgrounds_data = fetch_aurora_data()
    atomic_json_write(os.path.join(backend_dir, AURORA_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, AURORA_OFFSTREET_CACHE), offstreet_data)
    atomic_json_write(os.path.join(backend_dir, AURORA_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {AURORA_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {AURORA_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")
    print(f"Saved {AURORA_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


# --- City of Thornton Normalizer & Fetcher (City tier: priority 10) ---


def normalize_thornton_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    status = str(properties.get("STATUS") or "").strip().upper()
    if status != "EXIST":
        return None, None
    subtype = str(properties.get("SUBTYPE") or "").strip().upper()
    if subtype in {"STEP", "DOCK"}:
        return None, None
    name = _title_case_trail_name(properties.get("NAME")) or "Thornton Trail"
    geom = round_geometry_coords(geometry)
    if subtype in {"BIKE", "SHLD"}:
        fac = "On-Street Bike Lane" if subtype == "BIKE" else "Bikeable Shoulder"
        return (
            {
                "type": "Feature",
                "id": feature.get("id"),
                "geometry": geom,
                "properties": {
                    "BIKESTRESS": "None" if subtype == "BIKE" else "Medium",
                    "FACILITYTYPE": fac,
                    "STREETNAME": name,
                    "NAME": name,
                    "SOURCE_REGION": "thornton",
                    "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                    "SOURCE_LAYER": "Thornton_Trails",
                },
            },
            None,
        )
    surf = str(properties.get("SURFACE") or "").strip().upper()
    is_soft = surf in {"DIRT", "SOFT"}
    props = {
        "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
        "BICYCLES": "Yes",
        "EBIKE": "Yes",
        "NAME": name,
        "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        "SOURCE_REGION": "thornton",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Thornton_Trails",
    }
    w = _parse_width_ft(properties.get("WIDTH"))
    if w is not None:
        props["WIDTH_FT"] = w
    return (
        None,
        {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": props,
        },
    )


def fetch_thornton_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        THORNTON_TRAILS_URL,
        where="STATUS = 'EXIST'",
        out_fields="FID,STATUS,TYPE,SUBTYPE,SURFACE,WIDTH,NAME",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_trails:
        s_item, o_item = normalize_thornton_trail(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    return (
        _build_collection(
            stress_features,
            [THORNTON_TRAILS_URL],
            label="Thornton On-Street Bikeways",
        )
        if stress_features
        else {"type": "FeatureCollection", "metadata": {"source": THORNTON_TRAILS_URL, "feature_count": 0}, "features": []},
        _build_collection(
            offstreet_features,
            [THORNTON_TRAILS_URL],
            label="Thornton Trails",
        ),
    )


def sync_thornton(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_thornton_data()
    atomic_json_write(os.path.join(backend_dir, THORNTON_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, THORNTON_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {THORNTON_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {THORNTON_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


# --- City of Northglenn Playgrounds (City tier: priority 10) ---


def normalize_northglenn_playground(feature):
    properties = feature.get("properties") or {}
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    pg_type = str(properties.get("PLAYGROUND_TYPE") or "").strip()
    asset_type = str(properties.get("TYPE") or "").strip()
    if not pg_type and "play" not in asset_type.lower():
        return None
    notes = str(properties.get("NOTES") or "").strip()
    base = notes if (notes and len(notes) <= 60) else (f"Northglenn {pg_type} Playground" if pg_type else "Northglenn Playground")
    name = base if "playground" in base.lower() else f"{base} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("OBJECTID"),
            "PROPNAME": base,
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "PLAYGROUND_SUBTYPE": pg_type or asset_type,
            "SOURCE_REGION": "northglenn",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Northglenn_ParkAssets",
        },
    }


def fetch_northglenn_data(bbox=REGIONAL_QUERY_BBOX):
    raw_assets = fetch_arcgis_geojson_pages(
        NORTHGLENN_PARK_ASSETS_URL,
        where="PLAYGROUND_TYPE IS NOT NULL",
        out_fields="OBJECTID,TYPE,PLAYGROUND_TYPE,NOTES",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    playgrounds = [item for f in raw_assets if (item := normalize_northglenn_playground(f))]
    return _build_collection(
        playgrounds,
        [NORTHGLENN_PARK_ASSETS_URL],
        label="Northglenn Playgrounds",
        validate_lines=False,
    )


def sync_northglenn(backend_dir, replaced_regions):
    playgrounds_data = fetch_northglenn_data()
    atomic_json_write(os.path.join(backend_dir, NORTHGLENN_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {NORTHGLENN_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


# --- Commerce City Playgrounds (City tier: priority 10) ---


def normalize_commerce_city_playground(feature):
    properties = feature.get("properties") or {}
    if str(properties.get("Type") or "").strip().lower() != "playground":
        return None
    pt = _polygon_centroid_point(feature.get("geometry"))
    if not pt:
        return None
    park_name = str(properties.get("ParkName") or "").strip()
    if not park_name:
        return None
    name = park_name if "playground" in park_name.lower() else f"{park_name} Playground"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": pt,
        "properties": {
            "OBJECTID": properties.get("FID") or properties.get("OBJECTID"),
            "PROPNAME": park_name,
            "NAME": name,
            "PLAYTYPE": "Park Playground",
            "SOURCE_REGION": "commerce_city",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "CommerceCity_ParkAssets",
        },
    }


def fetch_commerce_city_data(bbox=REGIONAL_QUERY_BBOX):
    raw_assets = fetch_arcgis_geojson_pages(
        COMMERCE_CITY_PARK_ASSETS_URL,
        where="Type = 'Playground'",
        out_fields="FID,ParkName,Type",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    playgrounds = [item for f in raw_assets if (item := normalize_commerce_city_playground(f))]
    return _build_collection(
        playgrounds,
        [COMMERCE_CITY_PARK_ASSETS_URL],
        label="Commerce City Playgrounds",
        validate_lines=False,
    )


def sync_commerce_city(backend_dir, replaced_regions):
    playgrounds_data = fetch_commerce_city_data()
    atomic_json_write(os.path.join(backend_dir, COMMERCE_CITY_PLAYGROUNDS_CACHE), playgrounds_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {COMMERCE_CITY_PLAYGROUNDS_CACHE} ({len(playgrounds_data['features'])} playgrounds)")


# --- City of Brighton Normalizers & Fetcher (City tier: priority 10 / Streets 15) ---


def normalize_brighton_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    status = str(properties.get("Status") or "").strip().lower()
    if status and status != "existing":
        return None, None
    raw_type = str(properties.get("Type") or "").strip().lower()
    surf = str(properties.get("Surface") or "").strip().lower()
    raw_name = str(properties.get("Alias") or properties.get("Trail_Name") or "").strip()
    if raw_name.upper() in {"CFRT", "NULL", ""}:
        raw_name = str(properties.get("Trail_Name") or "").strip()
    name = _title_case_trail_name(raw_name) or "Brighton Trail"
    geom = round_geometry_coords(geometry)
    if raw_type == "bike lane":
        return (
            {
                "type": "Feature",
                "id": feature.get("id"),
                "geometry": geom,
                "properties": {
                    "BIKESTRESS": "None",
                    "FACILITYTYPE": "On-Street Bike Lane",
                    "STREETNAME": name,
                    "NAME": name,
                    "SOURCE_REGION": "brighton",
                    "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                    "SOURCE_LAYER": "Brighton_Trails",
                },
            },
            None,
        )
    if raw_type == "sharrow":
        return (
            {
                "type": "Feature",
                "id": feature.get("id"),
                "geometry": geom,
                "properties": {
                    "BIKESTRESS": "Medium",
                    "FACILITYTYPE": "Designated Bike Route",
                    "STREETNAME": name,
                    "NAME": name,
                    "SOURCE_REGION": "brighton",
                    "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                    "SOURCE_LAYER": "Brighton_Trails",
                },
            },
            None,
        )
    if "on street" in surf and "crosswalk" not in surf:
        return None, None
    is_soft = _is_soft_surface(surf)
    props = {
        "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
        "BICYCLES": "Yes",
        "EBIKE": "Yes",
        "NAME": name,
        "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
        "SOURCE_REGION": "brighton",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Brighton_Trails",
    }
    w = _parse_width_ft(properties.get("Trl_Width"))
    if w is not None:
        props["WIDTH_FT"] = w
    return (
        None,
        {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": props,
        },
    )


def normalize_brighton_street(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status and status != "active":
        return None
    cls = _parse_int_safe(properties.get("STREETCLASS"), default=-1)
    if cls in (4, 10, 11):  # Ramp, Alley, Private
        return None
    speed = _parse_speed_mph(properties.get("SPDLMT"), default=0)
    hwy = str(properties.get("HWYID") or "").strip()
    if hwy or cls in (1, 2, 3, 5, 6) or speed >= 40:
        stress = "High"
    elif cls == 7 or speed >= 30:
        stress = "Medium"
    elif cls in (8, 9) or (0 < speed <= 25):
        stress = "Low"
    else:
        return None
    name = _title_case_trail_name(properties.get("FULLSTREET")) or "Brighton Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "brighton",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Brighton_Streets",
        },
    }


def fetch_brighton_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        BRIGHTON_TRAILS_URL,
        where="Status = 'Existing'",
        out_fields="OBJECTID,Trail_Name,Alias,Status,Surface,Regional,Trl_Width,Type",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_streets = fetch_arcgis_geojson_pages(
        BRIGHTON_STREETS_URL,
        where="STATUS = 'Active'",
        out_fields="OBJECTID,FULLSTREET,STREETCLASS,STATUS,SPDLMT,HWYID",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_trails:
        s_item, o_item = normalize_brighton_trail(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    stress_features.extend(item for f in raw_streets if (item := normalize_brighton_street(f)))
    return (
        _build_collection(
            stress_features,
            [BRIGHTON_TRAILS_URL, BRIGHTON_STREETS_URL],
            label="Brighton Bikeways & Streets",
        ),
        _build_collection(
            offstreet_features,
            [BRIGHTON_TRAILS_URL],
            label="Brighton Trails",
        ),
    )


def sync_brighton(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_brighton_data()
    atomic_json_write(os.path.join(backend_dir, BRIGHTON_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, BRIGHTON_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {BRIGHTON_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {BRIGHTON_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


# --- City of Longmont Normalizers & Fetcher (City tier: priority 10 / HIN 12 / Streets 15) ---


def normalize_longmont_bicycle(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None, None
    cur_fac = str(properties.get("CurrentFacilityType") or "").strip()
    status = str(properties.get("Status") or "").strip().lower()
    if not cur_fac or cur_fac.lower() in {"none", "null"}:
        if status != "existing":
            return None, None
        cur_fac = str(properties.get("Fac_Type") or "").strip()
    fac_low = cur_fac.lower()
    if not fac_low or "future" in fac_low or fac_low in {"none", "null"}:
        return None, None

    lts = _parse_int_safe(properties.get("LTS_Score"), default=0)
    if lts in (1, 2):
        stress = "Low"
    elif lts == 3:
        stress = "Medium"
    elif lts >= 4:
        stress = "High"
    else:
        stress = "None"

    raw_name = str(properties.get("TRAILNAME") or properties.get("STREETNAME") or "").strip()
    name = _title_case_trail_name(raw_name) or "Longmont Bikeway"
    geom = round_geometry_coords(geometry)

    if "multi-use" in fac_low or "multi use" in fac_low or "trail" in fac_low:
        return (
            None,
            {
                "type": "Feature",
                "id": feature.get("id"),
                "geometry": geom,
                "properties": {
                    "FACILITYTYPE": "Multi-Use Path",
                    "BICYCLES": "Yes",
                    "EBIKE": "Yes",
                    "NAME": name,
                    "COMFORT_CLASS": "hard_surface",
                    "SOURCE_REGION": "longmont",
                    "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                    "SOURCE_LAYER": "Longmont_BicycleNetwork",
                },
            },
        )
    if "sidepath" in fac_low:
        return (
            None,
            {
                "type": "Feature",
                "id": feature.get("id"),
                "geometry": geom,
                "properties": {
                    "FACILITYTYPE": "Sidewalk",
                    "BICYCLES": "Yes",
                    "EBIKE": "Yes",
                    "NAME": name,
                    "SOURCE_TRAIL_TYPE": "detached sidewalk",
                    "COMFORT_CLASS": "hard_surface",
                    "SOURCE_REGION": "longmont",
                    "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                    "SOURCE_LAYER": "Longmont_BicycleNetwork",
                },
            },
        )
    if "protected" in fac_low:
        fac_type = "Protected Bike Lane"
        stress = "Low"
    elif "bike lane" in fac_low:
        fac_type = "On-Street Bike Lane"
    elif "bike route" in fac_low:
        fac_type = "Designated Bike Route"
    elif "shoulder" in fac_low:
        fac_type = "Bikeable Shoulder"
    else:
        return None, None

    return (
        {
            "type": "Feature",
            "id": feature.get("id"),
            "geometry": geom,
            "properties": {
                "BIKESTRESS": stress,
                "FACILITYTYPE": fac_type,
                "STREETNAME": name,
                "NAME": name,
                "SOURCE_REGION": "longmont",
                "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
                "SOURCE_LAYER": "Longmont_BicycleNetwork",
            },
        },
        None,
    )


def normalize_longmont_greenway(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    ttype = str(properties.get("TRAIL_TYPE") or "").strip().lower()
    if ttype and ttype != "existing":
        return None
    st_name = " ".join(
        p for p in (
            str(properties.get("STREET_NAM") or "").strip(),
            str(properties.get("STREET_TYP") or "").strip(),
        )
        if p
    )
    name = _title_case_trail_name(st_name) or ""
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "COMFORT_CLASS": "hard_surface",
            "SOURCE_REGION": "longmont",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Longmont_PrimaryGreenway",
        },
    }


def normalize_longmont_hin(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    name = _title_case_trail_name(properties.get("ROUTENAME")) or "Longmont High Injury Corridor"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": "High",
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "longmont",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_HIN,
            "SOURCE_LAYER": "Longmont_HIN",
        },
    }


def normalize_longmont_road(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    cls_def = str(properties.get("CLASS_DEF") or "").strip().lower()
    st_cls = str(properties.get("STREET_CLASS") or "").strip().lower()
    if any(skip in cls_def for skip in ("alley", "private", "priv", "ramp")) or st_cls in {"alley", "priv", "private", "ramp"}:
        return None
    speed = _parse_speed_mph(properties.get("SPEED"), default=0)
    if any(tok in cls_def for tok in ("arterial", "expressway")) or st_cls in {"arter", "express"} or speed >= 40:
        stress = "High"
    elif "collector" in cls_def or st_cls in {"pcol", "ncol"} or speed >= 30:
        stress = "Medium"
    elif "local" in cls_def or "neighborhood" in cls_def or st_cls == "local" or (0 < speed <= 25):
        stress = "Low"
    else:
        return None
    name = _title_case_trail_name(properties.get("STREETNAME")) or "Longmont Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "longmont",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Longmont_Roads",
        },
    }


def fetch_longmont_data(bbox=REGIONAL_QUERY_BBOX):
    raw_bike = fetch_arcgis_geojson_pages(
        LONGMONT_BICYCLE_URL,
        where="1=1",
        out_fields="OBJECTID,CurrentFacilityType,Fac_Type,LTS_Score,Status,CLASS_DEF,STREETNAME,SPEED,TRAILNAME",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_greenway = fetch_arcgis_geojson_pages(
        LONGMONT_GREENWAY_URL,
        where="TRAIL_TYPE = 'Existing'",
        out_fields="OBJECTID,STREET_NAM,STREET_TYP,TRAIL_TYPE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_hin = fetch_arcgis_geojson_pages(
        LONGMONT_HIN_URL,
        where="1=1",
        out_fields="OBJECTID,ROUTENAME",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_roads = fetch_arcgis_geojson_pages(
        LONGMONT_ROADS_URL,
        where="1=1",
        out_fields="OBJECTID,STREETNAME,CLASS_DEF,STREET_CLASS,SPEED",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = []
    offstreet_features = []
    for f in raw_bike:
        s_item, o_item = normalize_longmont_bicycle(f)
        if s_item:
            stress_features.append(s_item)
        if o_item:
            offstreet_features.append(o_item)
    offstreet_features.extend(item for f in raw_greenway if (item := normalize_longmont_greenway(f)))
    stress_features.extend(item for f in raw_hin if (item := normalize_longmont_hin(f)))
    stress_features.extend(item for f in raw_roads if (item := normalize_longmont_road(f)))

    return (
        _build_collection(
            stress_features,
            [LONGMONT_BICYCLE_URL, LONGMONT_HIN_URL, LONGMONT_ROADS_URL],
            label="Longmont Bicycle Network, HIN & Roads",
        ),
        _build_collection(
            offstreet_features,
            [LONGMONT_BICYCLE_URL, LONGMONT_GREENWAY_URL],
            label="Longmont Trails & Greenways",
        ),
    )


def sync_longmont(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_longmont_data()
    atomic_json_write(os.path.join(backend_dir, LONGMONT_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, LONGMONT_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {LONGMONT_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {LONGMONT_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


# --- Town of Lyons Normalizer & Fetcher (City tier: priority 10) ---


def normalize_lyons_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    bike_flag = str(properties.get("BIKE") or "").strip().lower()
    bicycles = "No" if bike_flag in {"no", "n", "prohibited", "closed"} else "Yes"
    ftype = str(properties.get("FEATURE_TY") or "").strip().lower()
    is_hard = (not _is_soft_surface(ftype)) and (
        _is_hard_surface(ftype) or "multi" in ftype or "greenway" in ftype
    )
    name = _title_case_trail_name(properties.get("FEATURE_NA")) or "Lyons Trail"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Multi-Use Path" if is_hard else "Soft Surface Trail",
            "BICYCLES": bicycles,
            "EBIKE": "Yes" if (bicycles == "Yes" and is_hard) else "No",
            "NAME": name,
            "COMFORT_CLASS": "hard_surface" if is_hard else "soft_surface",
            "SOURCE_REGION": "lyons",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Lyons_Trails",
        },
    }


def fetch_lyons_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        LYONS_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID_1,FEATURE_TY,FEATURE_NA,BIKE",
        order_by="OBJECTID_1",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    offstreet_features = [item for f in raw_trails if (item := normalize_lyons_trail(f))]
    return _build_collection(
        offstreet_features,
        [LYONS_TRAILS_URL],
        label="Lyons Trails",
    )


def sync_lyons(backend_dir, replaced_regions):
    offstreet_data = fetch_lyons_data()
    atomic_json_write(os.path.join(backend_dir, LYONS_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {LYONS_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


# --- Town of Berthoud Normalizers & Fetcher (City tier: priority 10 / Streets 15) ---


def normalize_berthoud_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    ttype = str(properties.get("Type") or "").strip().lower()
    complete = str(properties.get("Complete") or "").strip().lower()
    if ttype != "existing" and complete != "yes":
        return None
    surf = str(properties.get("Surface") or "").strip().lower()
    is_hard = _is_hard_surface(surf)
    name = _title_case_trail_name(properties.get("Name")) or "Berthoud Trail"
    props = {
        "FACILITYTYPE": "Multi-Use Path" if is_hard else "Soft Surface Trail",
        "BICYCLES": "Yes",
        "EBIKE": "Yes" if is_hard else "No",
        "NAME": name,
        "COMFORT_CLASS": "hard_surface" if is_hard else "soft_surface",
        "SOURCE_REGION": "berthoud",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Berthoud_Trails",
    }
    w = _parse_width_ft(properties.get("Trail_Width"))
    if w is not None:
        props["WIDTH_FT"] = w
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": props,
    }


def _classify_leta_road_stress(road_class, speed_mph):
    rc = str(road_class or "").strip().upper()
    if rc in {"ALLEY", "RAMP", "ACCESS", "CROSS-OVER"}:
        return None
    if rc.startswith("ARTERIAL") or rc.startswith("HWY") or rc == "INTRSTAT" or speed_mph >= 40:
        return "High"
    if rc.startswith("CLCTR") or rc == "FRONTAGE" or speed_mph >= 30:
        return "Medium"
    if rc == "LOCAL" or (0 < speed_mph <= 25):
        return "Low"
    return None


def normalize_berthoud_road(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    sub_status = str(properties.get("SUB_STATUS") or "").strip().upper()
    if sub_status and sub_status != "BUILT":
        return None
    speed = _parse_speed_mph(properties.get("SPEED"), default=0)
    stress = _classify_leta_road_stress(properties.get("ROAD_CLASS"), speed)
    if not stress:
        return None
    raw_name = str(properties.get("ST_FULLNAM") or properties.get("ST_FULLNAME") or "").strip()
    if not raw_name:
        raw_name = " ".join(
            p for p in (str(properties.get("ST_NAME") or "").strip(), str(properties.get("ST_TYPE") or "").strip()) if p
        )
    name = _title_case_trail_name(raw_name) or "Berthoud Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "berthoud",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Berthoud_Roads",
        },
    }


def fetch_berthoud_data(bbox=REGIONAL_QUERY_BBOX):
    raw_trails = fetch_arcgis_geojson_pages(
        BERTHOUD_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,Name,Type,Complete,Surface,Trail_Width",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_roads = fetch_arcgis_geojson_pages(
        BERTHOUD_ROADS_URL,
        where="SUB_STATUS = 'BUILT'",
        out_fields="OBJECTID,ST_FULLNAM,ST_NAME,ST_TYPE,ROAD_CLASS,SPEED,SUB_STATUS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = [item for f in raw_roads if (item := normalize_berthoud_road(f))]
    offstreet_features = [item for f in raw_trails if (item := normalize_berthoud_trail(f))]
    return (
        _build_collection(
            stress_features,
            [BERTHOUD_ROADS_URL],
            label="Berthoud Roads",
        ),
        _build_collection(
            offstreet_features,
            [BERTHOUD_TRAILS_URL],
            label="Berthoud Trails",
        ),
    )


def sync_berthoud(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_berthoud_data()
    atomic_json_write(os.path.join(backend_dir, BERTHOUD_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, BERTHOUD_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {BERTHOUD_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {BERTHOUD_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


# --- City of Loveland Normalizers & Fetcher (City tier: priority 10 / Streets 15) ---


def normalize_loveland_rectrail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("STATUS") or "").strip().lower()
    if status and status != "existing":
        return None
    raw_name = str(properties.get("ALTTRAILNAME") or properties.get("TYPE") or "").strip()
    if raw_name.lower() == "connection":
        raw_name = "Loveland Recreation Trail"
    name = _title_case_trail_name(raw_name) or "Loveland Recreation Trail"
    surf = str(properties.get("SURFACETYPE") or "Concrete").strip()
    is_soft = _is_soft_surface(surf)
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "FACILITYTYPE": "Soft Surface Trail" if is_soft else "Multi-Use Path",
            "BICYCLES": "Yes",
            "EBIKE": "Yes",
            "NAME": name,
            "COMFORT_CLASS": "soft_surface" if is_soft else "hard_surface",
            "SOURCE_REGION": "loveland",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Loveland_RecTrail",
        },
    }


def normalize_loveland_park_trail(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    road_bike = str(properties.get("ROADCYCLE") or "").strip().lower()
    mtb_bike = str(properties.get("MTBCYCLE") or "").strip().lower()
    bicycles = "No" if (road_bike == "no" and mtb_bike == "no") else "Yes"
    main_type = str(properties.get("MAIN_TYPE") or "").strip().lower()
    surf = str(properties.get("SURFTYPE") or "").strip().lower()
    is_hard = _is_hard_surface(surf) or _is_hard_surface(main_type)
    name = _title_case_trail_name(properties.get("NAME")) or "Loveland Trail"
    props = {
        "FACILITYTYPE": "Multi-Use Path" if is_hard else "Soft Surface Trail",
        "BICYCLES": bicycles,
        "EBIKE": "Yes" if (bicycles == "Yes" and is_hard) else "No",
        "NAME": name,
        "COMFORT_CLASS": "hard_surface" if is_hard else "soft_surface",
        "SOURCE_REGION": "loveland",
        "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
        "SOURCE_LAYER": "Loveland_NaturalAreaParkTrails",
    }
    w = _parse_width_ft(properties.get("WIDTH"))
    if w is not None:
        props["WIDTH_FT"] = w
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": props,
    }


def normalize_loveland_bike_lane(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    status = str(properties.get("Status") or "").strip().lower()
    # Loveland Bike_Lanes uses "Both" (continuous both-side lanes) and "Gaps"
    # (verified existing striped lanes with brief turn-lane/driveway gaps).
    # Reject any non-current planned, proposed, future, or retired records.
    if status and any(
        tok in status
        for tok in ("propos", "plan", "future", "retir", "remov", "inactiv", "closed", "concept", "construct")
    ):
        return None
    speed = _parse_speed_mph(properties.get("SPEEDLIMIT"), default=0)
    stress = "High" if speed >= 40 else ("Medium" if speed >= 35 else "None")
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "On-Street Bike Lane",
            "STREETNAME": "Loveland Bikeway",
            "NAME": "Loveland Bikeway",
            "SOURCE_REGION": "loveland",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Loveland_BikeLanes",
        },
    }


def normalize_loveland_bike_route(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    speed = _parse_speed_mph(properties.get("Speed_Rang"), default=0)
    stress = "Medium" if speed >= 35 else "Low"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "Designated Bike Route",
            "STREETNAME": "Loveland Bikeway",
            "NAME": "Loveland Bikeway",
            "SOURCE_REGION": "loveland",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY,
            "SOURCE_LAYER": "Loveland_BikeRoutes",
        },
    }


def normalize_loveland_road(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    if str(properties.get("BUILT") or "").strip().lower() == "no":
        return None
    if str(properties.get("PRIVATE") or "").strip().lower() == "yes":
        return None
    rc = str(properties.get("ROADCLASS") or "").strip().lower()
    if rc in {"alley", "ramp", "crossover"}:
        return None
    speed = _parse_speed_mph(properties.get("SPEEDLIMIT"), default=0)
    if rc.startswith("arterial") or rc.startswith("freeway") or speed >= 40:
        stress = "High"
    elif rc.startswith("collector") or speed >= 30:
        stress = "Medium"
    elif rc == "local" or (0 < speed <= 25):
        stress = "Low"
    else:
        return None
    name = _title_case_trail_name(properties.get("FULLNAME")) or "Loveland Street"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "loveland",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_CITY_STREET,
            "SOURCE_LAYER": "Loveland_Roads",
        },
    }


def fetch_loveland_data(bbox=REGIONAL_QUERY_BBOX):
    raw_rectrail = fetch_arcgis_geojson_pages(
        LOVELAND_RECTRAIL_URL,
        where="STATUS = 'Existing'",
        out_fields="OBJECTID,TYPE,STATUS,SURFACETYPE,ALTTRAILNAME",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_park_trails = fetch_arcgis_geojson_pages(
        LOVELAND_PARK_TRAILS_URL,
        where="1=1",
        out_fields="OBJECTID,NAME,MAIN_TYPE,SURFTYPE,ROADCYCLE,MTBCYCLE,WIDTH",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=1000,
        geometry_precision=6,
    )
    raw_lanes = fetch_arcgis_geojson_pages(
        LOVELAND_BIKE_LANES_URL,
        where="1=1",
        out_fields="FID,SPEEDLIMIT,Status",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_routes = fetch_arcgis_geojson_pages(
        LOVELAND_BIKE_ROUTES_URL,
        where="1=1",
        out_fields="FID,Speed_Rang",
        order_by="FID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    raw_roads = fetch_arcgis_geojson_pages(
        LOVELAND_ROADS_URL,
        where="BUILT = 'Yes'",
        out_fields="OBJECTID,FULLNAME,ROADCLASS,SPEEDLIMIT,BUILT,PRIVATE",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = [item for f in raw_lanes if (item := normalize_loveland_bike_lane(f))]
    stress_features.extend(item for f in raw_routes if (item := normalize_loveland_bike_route(f)))
    stress_features.extend(item for f in raw_roads if (item := normalize_loveland_road(f)))
    offstreet_features = [item for f in raw_rectrail if (item := normalize_loveland_rectrail(f))]
    offstreet_features.extend(item for f in raw_park_trails if (item := normalize_loveland_park_trail(f)))
    return (
        _build_collection(
            stress_features,
            [LOVELAND_BIKE_LANES_URL, LOVELAND_BIKE_ROUTES_URL, LOVELAND_ROADS_URL],
            label="Loveland Bikeways & Roads",
        ),
        _build_collection(
            offstreet_features,
            [LOVELAND_RECTRAIL_URL, LOVELAND_PARK_TRAILS_URL],
            label="Loveland Recreation & Park Trails",
        ),
    )


def sync_loveland(backend_dir, replaced_regions):
    stress_data, offstreet_data = fetch_loveland_data()
    atomic_json_write(os.path.join(backend_dir, LOVELAND_STRESS_CACHE), stress_data)
    atomic_json_write(os.path.join(backend_dir, LOVELAND_OFFSTREET_CACHE), offstreet_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {LOVELAND_STRESS_CACHE} ({len(stress_data['features'])} features)")
    print(f"Saved {LOVELAND_OFFSTREET_CACHE} ({len(offstreet_data['features'])} features)")


# --- Larimer County Roads (County tier: priority 25) ---


def normalize_larimer_county_road(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    sub_status = str(properties.get("SUB_STATUS") or "").strip().upper()
    if sub_status and sub_status != "BUILT":
        return None
    speed = _parse_speed_mph(properties.get("SPEED"), default=0)
    stress = _classify_leta_road_stress(properties.get("ROAD_CLASS"), speed)
    if not stress:
        return None
    name = _title_case_trail_name(properties.get("ST_FULLNAME")) or "Larimer County Road"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "larimer_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY_STREET,
            "SOURCE_LAYER": "LarimerCounty_Roads",
        },
    }


def fetch_larimer_county_data(bbox=REGIONAL_QUERY_BBOX):
    raw_roads = fetch_arcgis_geojson_pages(
        LARIMER_COUNTY_ROADS_URL,
        where="SUB_STATUS = 'BUILT'",
        out_fields="OBJECTID,ST_FULLNAME,ROAD_CLASS,SPEED,SUB_STATUS",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = [item for f in raw_roads if (item := normalize_larimer_county_road(f))]
    return _build_collection(
        stress_features,
        [LARIMER_COUNTY_ROADS_URL],
        label="Larimer County Roads",
    )


def sync_larimer_county(backend_dir, replaced_regions):
    stress_data = fetch_larimer_county_data()
    atomic_json_write(os.path.join(backend_dir, LARIMER_COUNTY_STRESS_CACHE), stress_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {LARIMER_COUNTY_STRESS_CACHE} ({len(stress_data['features'])} features)")


# --- Weld County Roads (County tier: priority 25) ---


def normalize_weld_county_road(feature):
    properties = feature.get("properties") or {}
    geometry = feature.get("geometry") or {}
    if geometry.get("type") not in {"LineString", "MultiLineString"}:
        return None
    lanes = _parse_int_safe(properties.get("THRULNQTY"), default=2)
    surf = _parse_int_safe(properties.get("PRISURF"), default=0)
    if lanes >= 4:
        stress = "High"
    elif surf in (1, 2, 3, 4):  # Paved HUTF surfaces
        stress = "Medium"
    else:
        stress = "Low"
    name = _title_case_trail_name(properties.get("ROUTENAME")) or "Weld County Road"
    return {
        "type": "Feature",
        "id": feature.get("id"),
        "geometry": round_geometry_coords(geometry),
        "properties": {
            "BIKESTRESS": stress,
            "FACILITYTYPE": "None",
            "STREETNAME": name,
            "NAME": name,
            "SOURCE_REGION": "weld_county",
            "SOURCE_PRIORITY": SOURCE_PRIORITY_COUNTY_STREET,
            "SOURCE_LAYER": "WeldCounty_HUTF_Roads",
        },
    }


def fetch_weld_county_data(bbox=REGIONAL_QUERY_BBOX):
    raw_roads = fetch_arcgis_geojson_pages(
        WELD_COUNTY_ROADS_URL,
        where="1=1",
        out_fields="OBJECTID,ROUTENAME,PRISURF,THRULNQTY",
        order_by="OBJECTID",
        bbox=bbox,
        page_size=2000,
        geometry_precision=6,
    )
    stress_features = [item for f in raw_roads if (item := normalize_weld_county_road(f))]
    return _build_collection(
        stress_features,
        [WELD_COUNTY_ROADS_URL],
        label="Weld County HUTF Roads",
    )


def sync_weld_county(backend_dir, replaced_regions):
    stress_data = fetch_weld_county_data()
    atomic_json_write(os.path.join(backend_dir, WELD_COUNTY_STRESS_CACHE), stress_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {WELD_COUNTY_STRESS_CACHE} ({len(stress_data['features'])} features)")


def _round_polygon_coords(coords, decimals=6):
    if not isinstance(coords, list):
        return coords
    if coords and isinstance(coords[0], (int, float)):
        return [round(float(coords[0]), decimals), round(float(coords[1]), decimals)]
    return [_round_polygon_coords(item, decimals) for item in coords]


def classify_drcog_pavement_kind(raw_type, raw_surface):
    t = str(raw_type or "").strip().lower()
    s = str(raw_surface or "").strip().lower()
    if t == "median":
        if s == "paved":
            return "median"
        return "median_green"
    if t == "corridor":
        if s == "unpaved":
            return "corridor_unpaved"
        return "corridor"
    return None


def fetch_drcog_pavement_polygons(bbox=REGIONAL_QUERY_BBOX, page_size=500, workers=4):
    """Fetch DRCOG 2024 Regional Planimetrics Edge-of-Pavement polygons for the Front Range."""
    from concurrent.futures import ThreadPoolExecutor

    base_params = {
        "where": "1=1",
        "outFields": "OBJECTID,Type,Surface",
        "returnGeometry": "true",
        "outSR": 4326,
        "f": "geojson",
        "orderByFields": "OBJECTID",
        "resultRecordCount": page_size,
        "geometryPrecision": 6,
    }
    if bbox is not None:
        base_params.update({
            "geometry": ",".join(str(v) for v in bbox),
            "geometryType": "esriGeometryEnvelope",
            "inSR": 4326,
            "spatialRel": "esriSpatialRelIntersects",
        })

    raw_features = None
    if workers and int(workers) > 1:
        try:
            count_params = dict(base_params, returnCountOnly="true", f="json")
            count_params.pop("resultRecordCount", None)
            count_params.pop("orderByFields", None)
            count_params.pop("outFields", None)
            count_params.pop("returnGeometry", None)
            count_params.pop("outSR", None)
            count_params.pop("geometryPrecision", None)
            total_count = int((request_json(DRCOG_PAVEMENT_POLYGONS_URL, count_params) or {}).get("count") or 0)
            if total_count > 0:
                offsets = list(range(0, total_count, page_size))

                def _fetch_page(offset):
                    last_exc = None
                    for attempt in range(3):
                        try:
                            page = request_json(DRCOG_PAVEMENT_POLYGONS_URL, dict(base_params, resultOffset=offset))
                            if not isinstance(page, dict) or "error" in page or not isinstance(page.get("features"), list):
                                raise RuntimeError(f"Bad DRCOG pavement page at offset {offset}: {str(page)[:200]}")
                            return page["features"]
                        except Exception as exc:
                            last_exc = exc
                            if attempt < 2:
                                import time
                                time.sleep(1.5 * (attempt + 1))
                    raise last_exc

                raw_features = []
                with ThreadPoolExecutor(max_workers=int(workers)) as pool:
                    for page_feats in pool.map(_fetch_page, offsets):
                        raw_features.extend(page_feats)
        except Exception as exc:
            print(f"[Pavement] Parallel count/fetch fallback to sequential: {exc}")
            raw_features = None

    if raw_features is None:
        raw_features = fetch_arcgis_geojson_pages(
            DRCOG_PAVEMENT_POLYGONS_URL,
            out_fields="OBJECTID,Type,Surface",
            order_by="OBJECTID",
            bbox=bbox,
            page_size=page_size,
            geometry_precision=6,
        )
    normalized = []
    for feat in raw_features:
        if not isinstance(feat, dict):
            continue
        geom = feat.get("geometry")
        if not isinstance(geom, dict) or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        coords = geom.get("coordinates")
        if not coords:
            continue
        props = feat.get("properties") or {}
        pave_kind = classify_drcog_pavement_kind(props.get("Type"), props.get("Surface"))
        if not pave_kind:
            continue
        normalized.append({
            "type": "Feature",
            "properties": {
                "pave_kind": pave_kind,
            },
            "geometry": {
                "type": geom["type"],
                "coordinates": _round_polygon_coords(coords, decimals=6),
            },
        })
    return {
        "type": "FeatureCollection",
        "metadata": {
            "source": "DRCOG 2024 Regional Planimetrics Edge of Pavement Polygons",
            "url": DRCOG_PAVEMENT_POLYGONS_URL,
            "bbox": list(bbox) if bbox is not None else None,
            "feature_count": len(normalized),
        },
        "features": normalized,
    }


def sync_drcog_pavement(backend_dir):
    pavement_data = fetch_drcog_pavement_polygons()
    out_path = os.path.join(backend_dir, DRCOG_PAVEMENT_CACHE)
    atomic_json_write(out_path, pavement_data)
    size_mb = os.path.getsize(out_path) / (1024.0 * 1024.0)
    print(f"Saved {DRCOG_PAVEMENT_CACHE} ({len(pavement_data['features'])} polygons, {size_mb:.1f} MiB)")
    return out_path


def sync_cotrex(backend_dir, replaced_regions):
    cotrex_data = fetch_cotrex_data()
    atomic_json_write(os.path.join(backend_dir, COTREX_OFFSTREET_CACHE), cotrex_data)
    replaced_regions.add(UNIFIED_GRAPH_ID)
    print(f"Saved {COTREX_OFFSTREET_CACHE} ({len(cotrex_data['features'])} features)")


def main():
    parser = argparse.ArgumentParser(description="Refresh validated routing GIS caches")
    parser.add_argument("--boulder", action="store_true", help="refresh City of Boulder GIS caches")
    parser.add_argument("--broomfield", action="store_true", help="refresh City & County of Broomfield GIS caches")
    parser.add_argument("--boulder-county", action="store_true", help="refresh Boulder County BLTS, BikeLinks, and Trails caches")
    parser.add_argument("--denver", action="store_true", help="refresh City & County of Denver GIS caches")
    parser.add_argument("--westminster", action="store_true", help="refresh City of Westminster GIS caches")
    parser.add_argument("--arvada", action="store_true", help="refresh City of Arvada GIS caches")
    parser.add_argument("--lakewood", action="store_true", help="refresh City of Lakewood & Wheat Ridge GIS caches")
    parser.add_argument("--erie", action="store_true", help="refresh Town of Erie GIS caches")
    parser.add_argument("--jeffco", action="store_true", help="refresh Jefferson County Bike Network, Trails & Streets caches")
    parser.add_argument("--adams-county", action="store_true", help="refresh Adams County Trails & Roads caches")
    parser.add_argument("--littleton", action="store_true", help="refresh City of Littleton Trails & Streets caches")
    parser.add_argument("--englewood", action="store_true", help="refresh City of Englewood Bike Routes, Trails & Roads caches")
    parser.add_argument("--sheridan", action="store_true", help="refresh City of Sheridan Bicycle Facilities caches")
    parser.add_argument("--greenwood-village", action="store_true", help="refresh City of Greenwood Village Trails & Playgrounds caches")
    parser.add_argument("--centennial", action="store_true", help="refresh City of Centennial Trails & Streets caches")
    parser.add_argument("--ssprd", action="store_true", help="refresh South Suburban Parks & Recreation Trails & Playgrounds caches")
    parser.add_argument("--arapahoe-county", action="store_true", help="refresh Arapahoe County Street Centerlines cache")
    parser.add_argument("--douglas-county", action="store_true", help="refresh Douglas County Trails & Playgrounds caches")
    parser.add_argument("--south-denver", action="store_true", help="refresh all South Denver Metro municipal & county GIS caches")
    parser.add_argument("--aurora", action="store_true", help="refresh City of Aurora Bike Lanes, Trails, Streets & Playgrounds caches")
    parser.add_argument("--thornton", action="store_true", help="refresh City of Thornton Trails & Bikeways caches")
    parser.add_argument("--northglenn", action="store_true", help="refresh City of Northglenn Playgrounds cache")
    parser.add_argument("--commerce-city", action="store_true", help="refresh Commerce City Playgrounds cache")
    parser.add_argument("--brighton", action="store_true", help="refresh City of Brighton Trails & Streets caches")
    parser.add_argument("--east-denver", action="store_true", help="refresh all East Denver Metro municipal GIS caches")
    parser.add_argument("--longmont", action="store_true", help="refresh City of Longmont Bicycle Network, Greenways, HIN & Roads caches")
    parser.add_argument("--lyons", action="store_true", help="refresh Town of Lyons Trails cache")
    parser.add_argument("--berthoud", action="store_true", help="refresh Town of Berthoud Trails & Roads caches")
    parser.add_argument("--loveland", action="store_true", help="refresh City of Loveland Trails, Bikeways & Roads caches")
    parser.add_argument("--larimer-county", action="store_true", help="refresh Larimer County Roads cache")
    parser.add_argument("--weld-county", action="store_true", help="refresh Weld County HUTF Roads cache")
    parser.add_argument("--north-front-range", action="store_true", help="refresh all North Front Range municipal & county GIS caches")
    parser.add_argument("--drcog", action="store_true", help="refresh DRCOG Regional Bicycle Facility Inventory, HIN, Signals, Counts, and Active Corridors caches")
    parser.add_argument("--drcog-calibration", action="store_true", help="refresh only DRCOG Bike Counts and Active Transportation Corridors caches")
    parser.add_argument("--pavement", action="store_true", help="refresh DRCOG 2024 Edge-of-Pavement polygon cache for high-zoom road rendering")
    parser.add_argument("--cotrex", action="store_true", help="refresh CPW COTREX Trails cache")
    parser.add_argument("--elevation", action="store_true", help="refresh USGS 3DEP 1/3 arc-second compact elevation grid")
    parser.add_argument("--build-tiles", action="store_true", help="rebuild bike-routes.pmtiles vector tiles")
    parser.add_argument("--no-build-tiles", action="store_true", help="skip rebuilding bike-routes.pmtiles after GIS sync")
    args = parser.parse_args()
    backend_dir = os.path.dirname(os.path.abspath(__file__))

    want_boulder = getattr(args, "boulder", False) is True
    want_broomfield = getattr(args, "broomfield", False) is True
    want_boulder_county = getattr(args, "boulder_county", False) is True
    want_denver = getattr(args, "denver", False) is True
    want_westminster = getattr(args, "westminster", False) is True
    want_arvada = getattr(args, "arvada", False) is True
    want_lakewood = getattr(args, "lakewood", False) is True
    want_erie = getattr(args, "erie", False) is True
    want_jeffco = getattr(args, "jeffco", False) is True
    want_adams_county = getattr(args, "adams_county", False) is True
    want_south_denver = getattr(args, "south_denver", False) is True
    want_littleton = want_south_denver or getattr(args, "littleton", False) is True
    want_englewood = want_south_denver or getattr(args, "englewood", False) is True
    want_sheridan = want_south_denver or getattr(args, "sheridan", False) is True
    want_greenwood_village = want_south_denver or getattr(args, "greenwood_village", False) is True
    want_centennial = want_south_denver or getattr(args, "centennial", False) is True
    want_ssprd = want_south_denver or getattr(args, "ssprd", False) is True
    want_arapahoe_county = want_south_denver or getattr(args, "arapahoe_county", False) is True
    want_douglas_county = want_south_denver or getattr(args, "douglas_county", False) is True
    want_east_denver = getattr(args, "east_denver", False) is True
    want_aurora = want_east_denver or getattr(args, "aurora", False) is True
    want_thornton = want_east_denver or getattr(args, "thornton", False) is True
    want_northglenn = want_east_denver or getattr(args, "northglenn", False) is True
    want_commerce_city = want_east_denver or getattr(args, "commerce_city", False) is True
    want_brighton = want_east_denver or getattr(args, "brighton", False) is True
    want_north_front_range = getattr(args, "north_front_range", False) is True
    want_longmont = want_north_front_range or getattr(args, "longmont", False) is True
    want_lyons = want_north_front_range or getattr(args, "lyons", False) is True
    want_berthoud = want_north_front_range or getattr(args, "berthoud", False) is True
    want_loveland = want_north_front_range or getattr(args, "loveland", False) is True
    want_larimer_county = want_north_front_range or getattr(args, "larimer_county", False) is True
    want_weld_county = want_north_front_range or getattr(args, "weld_county", False) is True
    want_drcog = getattr(args, "drcog", False) is True
    want_drcog_cal = getattr(args, "drcog_calibration", False) is True
    want_pavement = getattr(args, "pavement", False) is True
    want_cotrex = getattr(args, "cotrex", False) is True
    want_elevation = getattr(args, "elevation", False) is True
    any_data_flag = any([
        want_boulder,
        want_broomfield,
        want_boulder_county,
        want_denver,
        want_westminster,
        want_arvada,
        want_lakewood,
        want_erie,
        want_jeffco,
        want_adams_county,
        want_littleton,
        want_englewood,
        want_sheridan,
        want_greenwood_village,
        want_centennial,
        want_ssprd,
        want_arapahoe_county,
        want_douglas_county,
        want_aurora,
        want_thornton,
        want_northglenn,
        want_commerce_city,
        want_brighton,
        want_longmont,
        want_lyons,
        want_berthoud,
        want_loveland,
        want_larimer_county,
        want_weld_county,
        want_drcog,
        want_drcog_cal,
        want_pavement,
        want_cotrex,
        want_elevation,
    ])
    want_tiles_only = getattr(args, "build_tiles", False) is True and not any_data_flag

    if not want_tiles_only and not any_data_flag:
        want_boulder = want_broomfield = want_boulder_county = True
        want_denver = want_westminster = want_arvada = want_lakewood = want_erie = True
        want_jeffco = want_adams_county = want_drcog = want_cotrex = True
        want_littleton = want_englewood = want_sheridan = want_greenwood_village = True
        want_centennial = want_ssprd = want_arapahoe_county = want_douglas_county = True
        want_aurora = want_thornton = want_northglenn = want_commerce_city = want_brighton = True
        want_longmont = want_lyons = want_berthoud = want_loveland = True
        want_larimer_county = want_weld_county = True

    replaced_regions = set()
    try:
        if want_boulder:
            sync_boulder(backend_dir, replaced_regions)
        if want_broomfield:
            sync_broomfield(backend_dir, replaced_regions)
        if want_boulder_county:
            sync_boulder_county(backend_dir, replaced_regions)
        if want_denver:
            sync_denver(backend_dir, replaced_regions)
        if want_westminster:
            sync_westminster(backend_dir, replaced_regions)
        if want_arvada:
            sync_arvada(backend_dir, replaced_regions)
        if want_lakewood:
            sync_lakewood(backend_dir, replaced_regions)
        if want_erie:
            sync_erie(backend_dir, replaced_regions)
        if want_jeffco:
            sync_jeffco(backend_dir, replaced_regions)
        if want_adams_county:
            sync_adams_county(backend_dir, replaced_regions)
        if want_littleton:
            sync_littleton(backend_dir, replaced_regions)
        if want_englewood:
            sync_englewood(backend_dir, replaced_regions)
        if want_sheridan:
            sync_sheridan(backend_dir, replaced_regions)
        if want_greenwood_village:
            sync_greenwood_village(backend_dir, replaced_regions)
        if want_centennial:
            sync_centennial(backend_dir, replaced_regions)
        if want_ssprd:
            sync_ssprd(backend_dir, replaced_regions)
        if want_arapahoe_county:
            sync_arapahoe_county(backend_dir, replaced_regions)
        if want_douglas_county:
            sync_douglas_county(backend_dir, replaced_regions)
        if want_aurora:
            sync_aurora(backend_dir, replaced_regions)
        if want_thornton:
            sync_thornton(backend_dir, replaced_regions)
        if want_northglenn:
            sync_northglenn(backend_dir, replaced_regions)
        if want_commerce_city:
            sync_commerce_city(backend_dir, replaced_regions)
        if want_brighton:
            sync_brighton(backend_dir, replaced_regions)
        if want_longmont:
            sync_longmont(backend_dir, replaced_regions)
        if want_lyons:
            sync_lyons(backend_dir, replaced_regions)
        if want_berthoud:
            sync_berthoud(backend_dir, replaced_regions)
        if want_loveland:
            sync_loveland(backend_dir, replaced_regions)
        if want_larimer_county:
            sync_larimer_county(backend_dir, replaced_regions)
        if want_weld_county:
            sync_weld_county(backend_dir, replaced_regions)
        if want_drcog:
            sync_drcog(backend_dir, replaced_regions)
        elif want_drcog_cal:
            counts_data = fetch_drcog_bike_counts()
            atomic_json_write(os.path.join(backend_dir, DRCOG_BIKE_COUNTS_CACHE), counts_data)
            print(f"Saved {DRCOG_BIKE_COUNTS_CACHE} ({len(counts_data['features'])} stations)")
            corridors_data = fetch_drcog_active_corridors()
            atomic_json_write(os.path.join(backend_dir, DRCOG_ACTIVE_CORRIDORS_CACHE), corridors_data)
            print(f"Saved {DRCOG_ACTIVE_CORRIDORS_CACHE} ({len(corridors_data['features'])} features)")
        if want_cotrex:
            sync_cotrex(backend_dir, replaced_regions)
        if want_pavement:
            sync_drcog_pavement(backend_dir)
        if want_elevation:
            from sync_elevation_data import sync_elevation_data

            sync_elevation_data(backend_dir=backend_dir)
            replaced_regions.add(UNIFIED_GRAPH_ID)
    finally:
        if replaced_regions:
            replaced_regions.add(UNIFIED_GRAPH_ID)
        for region_id in sorted(replaced_regions):
            success, reason = invalidate_graph_cache(region_id)
            print(f"Proactive cache invalidation for {region_id}: {reason}")

    should_build_tiles = (
        getattr(args, "build_tiles", False)
        or (bool(replaced_regions) and not getattr(args, "no_build_tiles", False))
    )
    if should_build_tiles:
        from build_tiles import build_bike_routes_tiles

        build_bike_routes_tiles()


if __name__ == "__main__":
    main()
