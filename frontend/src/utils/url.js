export function experimentPathSegment(experiment) {
  return encodeURIComponent(experiment);
}

export function inventoryPath(unit) {
  return unit === "$broadcast" ? "/inventory" : `/inventory/${encodeURIComponent(unit)}`;
}

export function logUnitPath(unit, experiment) {
  if (experiment === "$experiment") return inventoryPath(unit);
  return unit === "$broadcast" ? "/pioreactors" : `/pioreactors/${encodeURIComponent(unit)}`;
}
