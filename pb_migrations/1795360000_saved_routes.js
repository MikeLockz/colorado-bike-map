/// <reference path="../pb_data/types.d.ts" />
migrate((app) => {
  const savedRoutes = new Collection({
    name: "saved_routes",
    type: "base",
    fields: [
      {
        name: "user",
        type: "relation",
        required: true,
        collectionId: "_pb_users_auth_",
        cascadeDelete: true,
        maxSelect: 1,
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
        name: "total_length_meters",
        type: "number",
      },
      {
        name: "notes",
        type: "text",
        max: 2000,
      },
    ],
    indexes: [
      "CREATE INDEX idx_saved_routes_user ON saved_routes (user)",
    ],
    listRule: "user = @request.auth.id",
    viewRule: "user = @request.auth.id",
    createRule: "@request.auth.id != '' && user = @request.auth.id",
    updateRule: "@request.auth.id != '' && user = @request.auth.id",
    deleteRule: "@request.auth.id != '' && user = @request.auth.id",
  });

  app.save(savedRoutes);
}, (app) => {
  try {
    const savedRoutes = app.findCollectionByNameOrId("saved_routes");
    app.delete(savedRoutes);
  } catch (e) {}
});
