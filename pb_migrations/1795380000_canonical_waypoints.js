/// <reference path="../pb_data/types.d.ts" />
migrate((app) => {
  const toCanonicalWaypoints = (rawList, defaultKind) => {
    if (!Array.isArray(rawList)) {
      return { changed: false, value: [] };
    }
    let changed = false;
    const out = [];
    for (let i = 0; i < rawList.length; i++) {
      const wp = rawList[i];
      if (Array.isArray(wp) && wp.length >= 2) {
        const lat = Number(wp[0]);
        const lon = Number(wp[1]);
        if (isFinite(lat) && isFinite(lon)) {
          out.push({ lat, lon, name: "", kind: defaultKind });
          changed = true;
        }
      } else if (wp && typeof wp === "object") {
        const lat = Number(wp.lat);
        const lon = Number(wp.lon);
        if (isFinite(lat) && isFinite(lon)) {
          const kind = wp.kind === "via" ? "via" : "stop";
          const name = typeof wp.name === "string" ? wp.name.trim().slice(0, 200) : "";
          if (wp.kind !== kind || wp.name !== name || wp.lat !== lat || wp.lon !== lon) {
            changed = true;
          }
          out.push({ lat, lon, name, kind });
        }
      }
    }
    return { changed, value: out };
  };

  // 1. Add waypoints json field to navigation_routes (fail loudly on error)
  const navRoutes = app.findCollectionByNameOrId("navigation_routes");
  if (!navRoutes.fields.getByName("waypoints")) {
    navRoutes.fields.add(new Field({
      name: "waypoints",
      type: "json",
    }));
    app.save(navRoutes);
  }

  // 2. Migrate saved_routes & shared_routes waypoints to canonical {lat, lon, name, kind}
  const routeCollections = ["saved_routes", "shared_routes"];
  for (let c = 0; c < routeCollections.length; c++) {
    const records = app.findAllRecords(routeCollections[c]);
    for (let i = 0; i < records.length; i++) {
      const record = records[i];
      const rawStr = record.getString("waypoints");
      if (!rawStr) continue;
      const parsed = JSON.parse(rawStr);
      const { changed, value } = toCanonicalWaypoints(parsed, "stop");
      if (changed) {
        record.set("waypoints", value);
        app.save(record);
      }
    }
  }

  // 3. Migrate global_configs presets waypoints to canonical objects
  const presetRecords = app.findRecordsByFilter("global_configs", "key = 'presets'", "", 1, 0);
  if (presetRecords.length > 0) {
    const presetRecord = presetRecords[0];
    const rawStr = presetRecord.getString("value");
    if (rawStr) {
      const presets = JSON.parse(rawStr);
      if (Array.isArray(presets)) {
        let anyChanged = false;
        for (let i = 0; i < presets.length; i++) {
          const preset = presets[i];
          if (preset && Array.isArray(preset.waypoints)) {
            const { changed, value } = toCanonicalWaypoints(preset.waypoints, "via");
            if (changed) {
              preset.waypoints = value;
              anyChanged = true;
            }
          }
        }
        if (anyChanged) {
          presetRecord.set("value", presets);
          app.save(presetRecord);
        }
      }
    }
  }
}, (app) => {
  const navRoutes = app.findCollectionByNameOrId("navigation_routes");
  if (navRoutes.fields.getByName("waypoints")) {
    navRoutes.fields.removeByName("waypoints");
    app.save(navRoutes);
  }
});
