export function googleNavigationUrl(lat, lon) {
  return `https://www.google.com/maps/dir/?api=1&destination=${encodeURIComponent(`${lat},${lon}`)}&travelmode=driving`;
}

const GOOGLE_MAPS_MOBILE_WAYPOINT_LIMIT = 3;
const GOOGLE_MAPS_STOPS_PER_SEGMENT = GOOGLE_MAPS_MOBILE_WAYPOINT_LIMIT + 1;

export function googleFullRouteSegments(stops) {
  const segments = [];
  for (let index = 0; index < stops.length; index += GOOGLE_MAPS_STOPS_PER_SEGMENT) {
    const segmentStops = stops.slice(index, index + GOOGLE_MAPS_STOPS_PER_SEGMENT);
    const destination = segmentStops.at(-1);
    const params = new URLSearchParams({
      api: "1",
      destination: `${destination.lat},${destination.lon}`,
      travelmode: "driving",
      dir_action: "navigate",
    });
    const waypoints = segmentStops.slice(0, -1)
      .map((stop) => `${stop.lat},${stop.lon}`);
    if (waypoints.length) params.set("waypoints", waypoints.join("|"));
    segments.push({ stops: segmentStops, url: `https://www.google.com/maps/dir/?${params}` });
  }
  return segments;
}

export function yandexNavigationUrl(lat, lon) {
  return `yandexnavi://build_route_on_map?lat_to=${encodeURIComponent(lat)}&lon_to=${encodeURIComponent(lon)}`;
}

export function yandexFullRouteSegments(stops) {
  return stops.map((stop) => ({
    stops: [stop],
    url: yandexNavigationUrl(stop.lat, stop.lon),
  }));
}

export function wazeNavigationUrl(lat, lon) {
  return `https://waze.com/ul?ll=${encodeURIComponent(`${lat},${lon}`)}&navigate=yes`;
}

export function launchYandexNavigation(lat, lon) {
  const fallbackUrl = `https://yandex.com/maps/?rtext=~${encodeURIComponent(`${lat},${lon}`)}`;
  const deepLink = yandexNavigationUrl(lat, lon);
  const handleVisibilityChange = () => {
    if (document.visibilityState === "hidden") window.clearTimeout(fallbackTimer);
  };
  const fallbackTimer = window.setTimeout(() => {
    document.removeEventListener("visibilitychange", handleVisibilityChange);
    if (document.visibilityState === "visible") window.location.assign(fallbackUrl);
  }, 1200);
  document.addEventListener("visibilitychange", handleVisibilityChange, { once: true });
  window.location.href = deepLink;
}
