"""The daily listing sync: sold, for-sale and pending listings against Zillow.

Used two ways:
- per city, by the /maintanance/maintain*Listings endpoints (the all-counties task), and
- per county, by county_listing_sync(), which Tasks_Update3Counties.py runs in-process on the server.
  A county search also finds homes outside city limits that carry a city's mailing address
  (Skyway "Seattle", Midland "Tacoma") and towns that aren't on the city list (Vashon, Concrete).
  It runs outside a web request because a whole county takes longer than the web worker's 300 s limit.
"""
import random
from datetime import datetime, timedelta

from app.DBFunc.BriefListingController import brieflistingcontroller
from app.DBFunc.WashingtonCitiesController import WashingtonCities
from app.DBFunc.WashingtonZonesController import washingtonzonescontroller
from app.DBModels.BriefListing import BriefListing
from app.RouteModel.BriefListingsVsApi import ZPIDinDBNotInAPI_FORSALE
from app.RouteModel.MarketTrends import HOME_TYPES
from app.ZillowAPI.ZillowAPICall import SearchZillowHomesByLocation, SearchZillowLandZpids
from app.ZillowAPI.ZillowDataProcessor import ListingLengthbyBriefListing, loadPropertyDataFromBrief, sold_timestamp
from app.config import Config, SW, RECENTLYSOLD, FOR_SALE, PENDING, AUCTIONITEM

MAX_SQFT = 10000
# Listed by FSBO and auction feeds the search doesn't cover, so missing from it says nothing about them
NO_RECHECK_COMMENTS = ["FSBO-Online.com", "Auction.com 2", AUCTIONITEM]
# Home types whose for-sale rows are re-checked when they drop out of the search.
# Manufactured homes and land used to be left out, so they stayed FOR_SALE forever.
RECHECK_HOMETYPES = Config.HOMETYPES + ['MULTI_FAMILY', SW.MANUFACTURED, SW.LOT]


def sold_stats(city):
    return {'city': city, 'total_api_results': 0, 'new_sold': 0, 'pending_to_sold': 0, 'forsale_to_sold': 0,
            'errors': 0, 'pending_to_sold_list': [], 'forsale_to_sold_list': []}


def for_sale_stats(city):
    return {'city': city, 'total_api_results': 0, 'active_homes': 0, 'new_for_sale': 0, 'price_changes': 0, 'mismanaged': 0,
            'rechecked': 0, 'recheck_deferred': 0, 'errors': 0, 'new_for_sale_list': [], 'price_changes_list': []}


def pending_stats(city):
    return {'city': city, 'total_pending_checked': 0, 'still_pending': 0, 'pending_to_forsale': 0,
            'pending_to_sold': 0, 'errors': 0, 'pending_to_forsale_list': [], 'pending_to_sold_list': []}


def rows_by_zpid(zpids, status=None, chunk=1000):
    """{zpid: BriefListing} for the zpids already in the database, optionally only those with a status."""
    zpids = list({int(z) for z in zpids if z})
    found = {}
    for i in range(0, len(zpids), chunk):
        query = BriefListing.query.filter(BriefListing.zpid.in_(zpids[i:i + chunk]))
        if status:
            query = query.filter(BriefListing.homeStatus == status)
        found.update({row.zpid: row for row in query.all()})
    return found


def to_brief_listings(raw, search_neigh, stats):
    """BriefListings from search results. search_neigh(listing) gives the area the listing is filed under."""
    listings = []
    for data in raw:
        # Skip a single malformed API record instead of failing the whole search
        try:
            listing = BriefListing.CreateBriefListing(data, None, None, None)
            listing.search_neigh = search_neigh(listing)
            listings.append(listing)
        except Exception as e:
            print(e, data.get('zpid'), 'Skipping malformed listing')
            stats['errors'] += 1
    return listings


def sync_sold(raw, search_neigh, stats, zonepolygons, doz=90):
    """Add newly sold homes and move pending/for-sale rows to sold."""
    listings = to_brief_listings(raw, search_neigh, stats)
    threshold = int((datetime.now() - timedelta(days=doz)).timestamp())
    in_db = rows_by_zpid(listing.zpid for listing in listings)
    new_sold = []

    for count, listing in enumerate(listings):
        row = in_db.get(listing.zpid)
        if row is not None and row.homeStatus == RECENTLYSOLD and (row.soldtime or 0) >= threshold:
            continue  # already recorded as sold
        if row is not None:
            try:
                if row.homeStatus == PENDING:
                    print(f'{listing} has changed from Pending to SOLD!!!')
                    stats['pending_to_sold'] += 1
                    stats['pending_to_sold_list'].append({'address': f"{listing.streetAddress}, {listing.city}",
                                                          'zpid': listing.zpid, 'price': listing.price})
                elif row.homeStatus == FOR_SALE:
                    print(f'{listing} has changed from For sale to Sold!!!')
                    stats['forsale_to_sold'] += 1
                    stats['forsale_to_sold_list'].append({'address': f"{listing.streetAddress}, {listing.city}",
                                                          'zpid': listing.zpid, 'price': listing.price})
                row.homeStatus = listing.homeStatus
                row.soldprice = listing.price
                row.price = listing.price
                row.soldtime = listing.soldtime
                row.getPropertyData()
                row.search_neigh = listing.search_neigh
                brieflistingcontroller.setZoneForBriefListing(row, zonepolygons)
                brieflistingcontroller.updateBriefListing(row)
            except Exception as e:
                print(e, listing, 'Error updating sold unit')
                stats['errors'] += 1
            continue

        try:
            print(f"{count} out of {len(listings)}")
            listing.getPropertyData()
            brieflistingcontroller.setZoneForBriefListing(listing, zonepolygons)
            new_sold.append(listing)
            stats['new_sold'] += 1
            if len(new_sold) > 100:
                brieflistingcontroller.SaveBriefListingArr(new_sold)
                new_sold = []
        except Exception as e:
            print(e, listing)
            stats['errors'] += 1

    brieflistingcontroller.SaveBriefListingArr(new_sold)
    return stats


def sync_for_sale(raw, search_neigh, stats, zonepolygons):
    """Add new for-sale listings and record price changes. Returns the zpids the search found."""
    listings = to_brief_listings(raw, search_neigh, stats)
    api = {listing.zpid: listing for listing in listings}
    # The same home types the trends count as sales, so months of supply compares like with like
    stats['active_homes'] += sum(1 for listing in api.values() if listing.homeType in HOME_TYPES)
    # Matched by zpid, so a listing filed under a neighbouring city isn't treated as new
    for_sale_db = rows_by_zpid(api.keys(), status=FOR_SALE)
    new_listings = []

    for count, (zpid, listing) in enumerate(api.items(), 1):
        print(count)
        row = for_sale_db.get(zpid)
        if row is not None:
            if row.price != listing.price:
                print(f"Price Change for {row}")
                print(f"From {row.price} to {listing.price}")
                stats['price_changes'] += 1
                stats['price_changes_list'].append({'address': f"{row.streetAddress}, {row.city}", 'zpid': row.zpid,
                                                    'old_price': row.price, 'new_price': listing.price,
                                                    'is_land': SW.LOT in (row.homeType, listing.homeType)})
                row.getPropertyData()
                row.search_neigh = listing.search_neigh
                row.price = listing.price
                row.lpctime = datetime.now().timestamp()
                brieflistingcontroller.updateBriefListing(row)
            continue

        try:
            if listing.homeType == SW.LOT:
                continue
            listing.getPropertyData()
            brieflistingcontroller.setZoneForBriefListing(listing, zonepolygons)
            new_listings.append(listing)
            stats['new_for_sale'] += 1
            stats['new_for_sale_list'].append({'address': f"{listing.streetAddress}, {listing.city}",
                                               'zpid': listing.zpid, 'price': listing.price})
            if len(new_listings) > 10:
                brieflistingcontroller.SaveBriefListingArr(new_listings)
                new_listings = []
        except Exception as e:
            print(e, listing)
            stats['errors'] += 1

    brieflistingcontroller.SaveBriefListingArr(new_listings)
    return set(api)


def retire_stale_for_sale(candidates, on_zillow, stats, doz=180, max_rechecks=None):
    """Re-check, one zpid at a time, FOR_SALE rows the search no longer returns: pending, sold or off market.

    candidates: FOR_SALE rows for the searched area, read before this run's new listings were saved.
    on_zillow: zpids the search found for sale, land included.
    max_rechecks caps the zpid lookups in one run; the rest wait for the next run (picked at random,
    so rows that stay for sale but outside the search can't crowd out the others).
    """
    candidates = [row for row in candidates
                  if row.zpid not in on_zillow
                  and (row.livingArea or 0) <= MAX_SQFT
                  and row.waybercomments not in NO_RECHECK_COMMENTS]
    random.shuffle(candidates)
    if max_rechecks is not None and len(candidates) > max_rechecks:
        stats['recheck_deferred'] += len(candidates) - max_rechecks
        candidates = candidates[:max_rechecks]

    mismanaged = {}
    for count, row in enumerate(candidates, 1):
        print(f'Re-checking {count} of {len(candidates)}: {row.zpid}')
        mismanaged = ZPIDinDBNotInAPI_FORSALE(row.zpid, doz, mismanaged)
    stats['rechecked'] += len(candidates)
    stats['mismanaged'] += len(mismanaged)
    return stats


def sync_pendings(rows, stats):
    """Check each PENDING row: back on the market, sold, or still pending."""
    stats['total_pending_checked'] += len(rows)
    for row in rows:
        try:
            propertydata = loadPropertyDataFromBrief(row)
            api_listing = BriefListing.CreateBriefListingFromPropertyData(propertydata, None, None, row.search_neigh)
            status = propertydata['homeStatus']

            if status == PENDING:
                print(f'{row} still pending.')
                stats['still_pending'] += 1
            elif status == FOR_SALE:
                print(f'{row} has changed from Pending to For Sale!!!')
                stats['pending_to_forsale'] += 1
                stats['pending_to_forsale_list'].append({'address': f"{row.streetAddress}, {row.city}",
                                                         'zpid': row.zpid, 'price': api_listing.price})
                row.homeStatus = status
                row.getPropertyData(propertydata)
                brieflistingcontroller.updateBriefListing(row)
            elif status == RECENTLYSOLD:
                stats['pending_to_sold'] += 1
                stats['pending_to_sold_list'].append({'address': f"{row.streetAddress}, {row.city}",
                                                      'zpid': row.zpid, 'price': api_listing.price})
                row.homeStatus = status
                row.getPropertyData(propertydata)
                listresults = ListingLengthbyBriefListing(propertydata)
                row.soldtime = sold_timestamp(propertydata, listresults)
                row.dateSold = row.soldtime
                brieflistingcontroller.updateBriefListing(row)
        except Exception as e:
            print(e, row)
            stats['errors'] += 1
    return stats


def for_sale_rows(search_neighs, homeStatus=FOR_SALE, hometypes=RECHECK_HOMETYPES):
    """Rows with a status filed under any of these areas."""
    query = BriefListing.query.filter(BriefListing.search_neigh.in_(list(search_neighs)),
                                      BriefListing.homeStatus == homeStatus)
    if hometypes:
        query = query.filter(BriefListing.homeType.in_(hometypes))
    return query.all()


def county_listing_sync(counties, sold_doz=90, sold_window='90_days', forsale_doz=180, max_rechecks=600):
    """Sold, for-sale and pending sync for whole counties, run in-process (no web request time limit).

    Listings are filed (search_neigh) under their own address city. The stale re-check and the pending
    check cover the counties' cities plus any town the searches turned up that isn't on any county's city
    list. Stale rows are checked against every county searched in the run, so a home filed under a city that
    spans two counties (Bothell) isn't re-checked just because it was found in the other county.

    Returns {county: {'sold': stats, 'for_sale': stats, 'pending': stats}, '_stale': stats, '_failures': [...]}.
    """
    zonepolygons = washingtonzonescontroller.load_zone_polygons()
    own_city = lambda listing: listing.city
    result = {county: {} for county in counties}
    failures = []

    listed = {}  # lower-case city name -> county, for every county on the city list
    for c in WashingtonCities.query.all():
        if c.City:
            listed[c.City.lower()] = c.county
    areas = {c.City: c.county for c in WashingtonCities.query.filter(WashingtonCities.county.in_(counties)).all()}

    def note_towns(raw, county):
        # Towns the county search found that no county's city list knows (Vashon, Hat Island, "Sedro Woolley")
        for data in raw:
            city = data.get('city')
            if city and city.lower() not in listed:
                areas.setdefault(city, county)

    on_zillow = set()
    forsale_failed = False
    for county in counties:
        location = f"{county} County"
        try:
            raw = SearchZillowHomesByLocation(location, status="Sold", soldInLast=sold_window, max_sqft=MAX_SQFT)
            stats = sold_stats(location)
            stats['total_api_results'] = len(raw)
            note_towns(raw, county)
            result[county]['sold'] = sync_sold(raw, own_city, stats, zonepolygons, doz=sold_doz)
        except Exception as e:
            failures.append(f"{county} sold: {str(e)[:200]}")

        try:
            raw = SearchZillowHomesByLocation(location, status="For_Sale", max_sqft=MAX_SQFT)
            land = SearchZillowLandZpids(location)
            stats = for_sale_stats(location)
            stats['total_api_results'] = len(raw)
            note_towns(raw, county)
            result[county]['for_sale'] = stats
            on_zillow |= sync_for_sale(raw, own_city, stats, zonepolygons) | land
        except Exception as e:
            failures.append(f"{county} for sale: {str(e)[:200]}")
            forsale_failed = True

    stale = for_sale_stats('stale re-check')
    if forsale_failed:
        # Without a county's results every listing in it would look stale
        failures.append("stale re-check skipped: a county's for-sale search failed")
    else:
        try:
            retire_stale_for_sale(for_sale_rows(areas), on_zillow, stale, doz=forsale_doz, max_rechecks=max_rechecks)
        except Exception as e:
            failures.append(f"stale re-check: {str(e)[:200]}")

    for county in counties:
        try:
            names = [name for name, c in areas.items() if c == county]
            rows = for_sale_rows(names, homeStatus=PENDING, hometypes=None)
            result[county]['pending'] = sync_pendings(rows, pending_stats(f"{county} County"))
        except Exception as e:
            failures.append(f"{county} pending: {str(e)[:200]}")

    result['_stale'] = stale
    result['_areas'] = len(areas)
    result['_failures'] = failures
    return result
