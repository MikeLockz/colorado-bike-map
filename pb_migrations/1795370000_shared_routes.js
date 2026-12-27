/// <reference path="../pb_data/types.d.ts" />
migrate((app) => {
  const sharedRoutes = new Collection({
    name: "shared_routes",
    type: "base",
    fields: [
      {
        name: "share_token",
        type: "text",
        required: true,
        max: 64,
      },
      {
        name: "name",
        type: "text",
        required: true,
        max: 160,
      },
      {
        name: "start_lat",
        type: "number",
        required: true,
      },
      {
        name: "start_lon",
        type: "number",
        required: true,
      },
      {
        name: "end_lat",
        type: "number",
        required: true,
      },
      {
        name: "end_lon",
        type: "number",
        required: true,
      },
      {
        name: "start_point_name",
        type: "text",
        max: 200,
      },
      {
        name: "end_point_name",
        type: "text",
        max: 200,
      },
      {
        name: "waypoints",
        type: "json",
      },
      {
        name: "region",
        type: "text",
        max: 64,
      },
      {
        name: "weights",
        type: "json",
      },
      {
        name: "offsets",
        type: "json",
      },
      {
        name: "total_length_meters",
        type: "number",
      },
      {
        name: "elevation_gain_meters",
        type: "number",
      },
      {
        name: "notes",
        type: "text",
        max: 2000,
      },
    ],
    indexes: [
      "CREATE UNIQUE INDEX idx_shared_routes_token ON shared_routes (share_token)",
    ],
    listRule: "",
    viewRule: "",
    createRule: "",
    updateRule: null,
    deleteRule: null,
  });

  app.save(sharedRoutes);
}, (app) => {
  try {
    const sharedRoutes = app.findCollectionByNameOrId("shared_routes");
    app.delete(sharedRoutes);
  } catch (e) {}
});
