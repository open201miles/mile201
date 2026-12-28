// Invoke the same two pure resolvers as ControlCenter. No MCP transport, filesystem scan or tool dispatch.
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { pathToFileURL } from "node:url";

const moduleUrl = (file) => pathToFileURL(join(process.argv[2], "dist", file)).href;
const { findSkills } = await import(moduleUrl("skillFinder.js"));
const { resolveSemanticRoute } = await import(moduleUrl("semanticRouting.js"));
const { map, queries } = JSON.parse(readFileSync(0, "utf8"));
const inventory = map.skills.map(({ id, category, description }) => ({
  name: id, category, description, tags: [], aliases: [], status: "active",
  version: null, type: null, deployed: true, hasSkillMd: true, absolutePath: "",
}));
const names = (hits) => hits.map((hit) => hit.skill.name);
const results = queries.map(({ intent, expert, parent }) => {
  const found = findSkills(intent, inventory, 5);
  const review = resolveSemanticRoute(map, inventory, {
    intent, selectedExpertId: expert ?? undefined, selectedRoleId: parent ?? undefined, limit: 5,
  });
  if (review.schema !== "ellmos.controlcenter.semantic-route.v1" ||
      (review.selection.role?.id ?? null) !== parent ||
      review.verified_endpoints.some((e) => e.resolution !== "explicit-live" || e.deployed !== true)) {
    throw new Error("Unconfirmed selection");
  }
  return {
    authority: review.authority.execution_authority,
    expert: review.selection.expert?.id ?? null, status: review.status,
    verified: review.verified_endpoints.map((e) => e.skill),
    found: names(found), matched: names(review.live_resolver_candidates),
  };
});
process.stdout.write(JSON.stringify(results));
