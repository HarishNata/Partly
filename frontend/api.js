// Live data from the Partly backend (backend/partly/api/main.py).
// Maps API results into the listing shape app.js renders. If the API is unreachable
// (e.g. the page is opened as a static file), app.js falls back to window.MOCK.
window.PartlyAPI = (() => {
  const MODE_LABEL = { walk: "Walk", bike: "Bike", drive: "Drive" };

  async function get(path, params = {}) {
    const qs = new URLSearchParams(
      Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "")
    );
    const res = await fetch(`/api/${path}${qs.toString() ? `?${qs}` : ""}`, { headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error(`API ${path} returned ${res.status}`);
    return res.json();
  }

  function addDays(iso, days) {
    const d = new Date(`${iso}T12:00`);
    d.setDate(d.getDate() + days);
    return d.toISOString().slice(0, 10);
  }

  function toListing(r, mode, destName) {
    const minutes = r.commute ? r.commute[mode] : undefined;
    const estimated = r.commute_method === "estimate";
    return {
      id: String(r.id),
      title: r.title,
      address: r.address,
      area: r.neighborhood || r.city,
      rent: r.effective_rent,
      rentPerPerson: r.rent_per_person_est,
      perPersonOnly: r.rent == null && r.rent_per_person != null,
      beds: r.beds,
      baths: r.baths,
      sqft: r.sqft,
      source: r.source_label,
      url: r.url,
      available: r.available_date,
      commute: minutes ?? null,
      route: minutes != null ? `${MODE_LABEL[mode]} to ${destName}${estimated ? " (est.)" : ""}` : "Commute unknown",
      reviews: null,
      reviewCount: 0,
      description: r.description,
      amenities: (r.amenities || []).slice(0, 6),
      photo: (r.photos || [])[0] || null,
      landlord: (r.landlord && r.landlord.name) || "Owner not listed",
      contact: r.landlord,
      hasOwner: !!r.landlord, // false: the source names no owner, so there's nobody to message
      daysListed: r.days_listed,
      otherSources: (r.sources || []).filter((s) => s.active).length - 1,
      outreach: "none",
    };
  }

  // Ask the API for a generous slice around the intake so the client can rank and flag
  // "slightly over budget / commute" listings the same way it does for mock data.
  async function loadListings(intake) {
    const meta = await get("meta");
    const dest = meta.market.destinations[0];
    const mode = intake.mode || "walk";
    const body = await get("listings", {
      max_rent: Math.round(intake.budget * 1.25),
      max_commute: Math.round(intake.maxCommute * 1.5),
      mode,
      available_by: intake.moveIn ? addDays(intake.moveIn, 45) : null,
      sort: "rent",
      limit: 300,
    });
    const shortName = dest.name.split(",")[0];
    return {
      meta,
      destination: dest.name,
      total: body.total,
      listings: body.results.map((r) => toListing(r, mode, shortName)),
    };
  }

  return { loadListings, get };
})();
