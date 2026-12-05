import type { NextConfig } from "next";

const config: NextConfig = {
  // Container Apps serves this from a slim image; standalone keeps it small.
  output: "standalone",
  reactStrictMode: true,
  // Dev only, and it has bitten once already. A browser pointed at
  // 127.0.0.1:3000 is a different origin from one at localhost:3000, and Next
  // refuses to serve its own dev chunks across that line. The page still
  // renders — server-side — so it looks like a working app with an empty
  // database rather than one that never hydrated: no API calls, no errors in
  // the UI, "No matches yet" under a shortlist that is sitting in Postgres.
  // The API's CORS list already names both spellings; this is the other half.
  allowedDevOrigins: ["127.0.0.1", "localhost"],
};

export default config;
