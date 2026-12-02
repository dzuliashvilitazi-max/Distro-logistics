import { useEffect, useRef, useState } from "react";
import { MapContainer, Marker, Polyline, Popup, TileLayer, useMap } from "react-leaflet";
import L from "leaflet";
import { Clock3, Loader2, LocateFixed, Radio } from "lucide-react";
import { API, api, formatApiError } from "@/lib/api";
import { isGoogleMapsConfigured, loadGoogleMapsApi, optimizeRemainingTrafficRoute } from "@/lib/googleMaps";
import { useI18n } from "@/context/I18nContext";
import { useSupplierWarehouse } from "@/context/SupplierWarehouseContext";
import "leaflet/dist/leaflet.css";

const FALLBACK_CENTER = [41.7151, 44.8271];

function distanceMeters(first, second) {
  const radians = (degrees) => degrees * Math.PI / 180;
  const latitudeDelta = radians(second.lat - first.lat);
  const longitudeDelta = radians(second.lon - first.lon);
  const latitudeOne = radians(first.lat);
  const latitudeTwo = radians(second.lat);
  const haversine = Math.sin(latitudeDelta / 2) ** 2
    + Math.cos(latitudeOne) * Math.cos(latitudeTwo) * Math.sin(longitudeDelta / 2) ** 2;
  return 6_371_000 * 2 * Math.atan2(Math.sqrt(haversine), Math.sqrt(1 - haversine));
}

function driverIcon() {
  return L.divIcon({
    className: "route-marker-container",
    html: '<span class="route-marker route-marker-origin">D</span>',
    iconSize: [34, 34],
    iconAnchor: [17, 17],
  });
}

function FitDrivers({ drivers }) {
  const map = useMap();
  useEffect(() => {
    const points = drivers
      .filter((driver) => driver.driver_location)
      .map((driver) => [driver.driver_location.lat, driver.driver_location.lon]);
    if (points.length === 1) map.flyTo(points[0], 13, { duration: 0.4 });
    else if (points.length > 1) map.fitBounds(L.latLngBounds(points), { padding: [36, 36], maxZoom: 13 });
  }, [drivers, map]);
  return null;
}

function websocketUrl(warehouseId) {
  const root = API.replace(/^http:/, "ws:").replace(/^https:/, "wss:").replace(/\/api\/?$/, "");
  const url = new URL(`${root}/ws/supplier/live-drivers`);
  if (warehouseId && warehouseId !== "all") url.searchParams.set("warehouse_id", warehouseId);
  return url.toString();
}

export default function LiveDriverMap() {
  const { t, lang } = useI18n();
  const { activeWarehouseId } = useSupplierWarehouse();
  const [drivers, setDrivers] = useState([]);
  const [loading, setLoading] = useState(true);
  const [connected, setConnected] = useState(false);
  const [error, setError] = useState("");
  const [etaByRoute, setEtaByRoute] = useState({});
  const driversRef = useRef(drivers);
  const etaRequestedAt = useRef(new Map());
  const replanState = useRef(new Map());
  const mounted = useRef(false);

  useEffect(() => {
    driversRef.current = drivers;
  }, [drivers]);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    let active = true;
    let socket;
    let reconnectTimer;
    const loadSnapshot = async () => {
      try {
        const { data } = await api.get("/supplier/live-drivers", {
          params: activeWarehouseId && activeWarehouseId !== "all" ? { warehouse_id: activeWarehouseId } : {},
        });
        if (active) setDrivers(data.drivers || []);
      } catch (requestError) {
        if (active) setError(formatApiError(requestError.response?.data?.detail));
      } finally {
        if (active) setLoading(false);
      }
    };
    const connect = () => {
      if (!active) return;
      socket = new WebSocket(websocketUrl(activeWarehouseId));
      socket.onopen = () => {
        const token = localStorage.getItem("distro_token");
        if (!token) {
          socket.close(1008, "Missing access token");
          return;
        }
        socket.send(JSON.stringify({ token }));
        setConnected(true);
      };
      socket.onmessage = (event) => {
        try {
          const message = JSON.parse(event.data);
          if (message.type === "snapshot") setDrivers(message.drivers || []);
          if (message.type === "location") {
            setDrivers((current) => {
              const matchesDriver = (driver) => driver.route_id === message.route_id
                || (message.driver_id && driver.driver_id === message.driver_id);
              const index = current.findIndex(matchesDriver);
              if (index < 0) return [...current, {
                route_id: message.route_id, driver_id: message.driver_id, driver_name: message.driver_name,
                driver_phone: message.driver_phone, warehouse_id: message.warehouse_id,
                driver_location: message.driver_location, geometry: message.geometry, orders: [],
                deliveries: [], tracking_active: true,
                movement_path: [[message.driver_location.lat, message.driver_location.lon]],
              }];
              return current.map((driver) => {
                if (!matchesDriver(driver)) return driver;
                const previousLocation = driver.driver_location;
                const isStationary = previousLocation
                  && distanceMeters(previousLocation, message.driver_location) < 75;
                const stationarySince = isStationary
                  ? driver.stationary_since || previousLocation.recorded_at || message.driver_location.recorded_at
                  : null;
                const stoppedDuration = stationarySince
                  ? Math.max(0, (Date.parse(message.driver_location.recorded_at) - Date.parse(stationarySince)) / 1000)
                  : 0;
                const movementPath = [
                  ...(driver.movement_path || []),
                  [message.driver_location.lat, message.driver_location.lon],
                ].slice(-120);
                return {
                  ...driver,
                  ...message,
                  tracking_active: true,
                  movement_path: movementPath,
                  stationary_since: stationarySince,
                  stopped_duration_seconds: stoppedDuration,
                };
              });
            });
          }
          if (message.type === "order_status") {
            setDrivers((current) => current.map((driver) => {
              if (driver.route_id !== message.route_id) return driver;
              const deliveries = (driver.deliveries || []).map((delivery) => delivery.order_id === message.order_id
                ? { ...delivery, status: message.status }
                : delivery);
              const pending = deliveries.filter((delivery) => ["Processing", "In Transit"].includes(delivery.status));
              return {
                ...driver,
                deliveries,
                completed_deliveries: deliveries.filter((delivery) => delivery.status === "Delivered").length,
                remaining_deliveries: pending.length,
                next_stop: pending.sort((left, right) => left.sequence - right.sequence)[0] || null,
              };
            }));
          }
          if (message.type === "route_updated") {
            setEtaByRoute((current) => {
              const next = { ...current };
              delete next[message.route_id];
              return next;
            });
            setDrivers((current) => current.map((driver) => {
              if (driver.route_id !== message.route_id) return driver;
              const deliveries = message.deliveries || driver.deliveries || [];
              const pending = deliveries.filter((delivery) => ["Processing", "In Transit"].includes(delivery.status));
              return {
                ...driver,
                origin: message.origin,
                geometry: message.geometry,
                deliveries,
                total_deliveries: message.total_deliveries,
                completed_deliveries: message.completed_deliveries,
                remaining_deliveries: message.remaining_deliveries,
                next_stop: pending.sort((left, right) => left.sequence - right.sequence)[0] || null,
              };
            }));
          }
          if (message.type === "route_completed") {
            setEtaByRoute((current) => {
              const next = { ...current };
              delete next[message.route_id];
              return next;
            });
            setDrivers((current) => current.map((driver) => driver.route_id === message.route_id
              ? {
                ...driver, route_id: null, tracking_active: false, driver_location: null,
                geometry: [], orders: [], remaining_deliveries: 0, next_stop: null,
                movement_path: [], stationary_since: null, stopped_duration_seconds: 0,
              }
              : driver));
          }
        } catch (parseError) {
          console.error("Invalid driver tracking event:", parseError);
        }
      };
      socket.onclose = () => {
        setConnected(false);
        if (active) reconnectTimer = window.setTimeout(connect, 3000);
      };
      socket.onerror = () => socket.close();
    };
    loadSnapshot();
    connect();
    return () => {
      active = false;
      window.clearTimeout(reconnectTimer);
      socket?.close();
    };
  }, [activeWarehouseId]);

  useEffect(() => {
    if (!isGoogleMapsConfigured) return undefined;
    let active = true;
    const replanRoutes = async () => {
      const candidates = driversRef.current.filter((driver) => driver.route_id && driver.tracking_active
        && driver.driver_location && driver.deliveries?.some((delivery) => ["Processing", "In Transit"].includes(delivery.status)));
      if (!candidates.length) return;
      try {
        const google = await loadGoogleMapsApi();
        if (!active || !mounted.current) return;
        for (const driver of candidates) {
          const currentLocation = { lat: Number(driver.driver_location.lat), lon: Number(driver.driver_location.lon) };
          const pendingSignature = driver.deliveries
            .filter((delivery) => ["Processing", "In Transit"].includes(delivery.status))
            .sort((left, right) => left.sequence - right.sequence)
            .map((delivery) => delivery.order_id)
            .join("|");
          const previous = replanState.current.get(driver.route_id);
          const movedOffLastPlan = previous && distanceMeters(previous.location, currentLocation) >= 700;
          const deliveriesChanged = previous && pendingSignature !== previous.pendingSignature;
          if (previous && (!movedOffLastPlan && !deliveriesChanged || Date.now() - previous.requestedAt < 60000)) continue;

          replanState.current.set(driver.route_id, {
            location: currentLocation,
            pendingSignature,
            requestedAt: Date.now(),
          });
          try {
            const plan = await optimizeRemainingTrafficRoute(driver, google);
            if (!active || !plan) continue;
            const { data } = await api.put(`/delivery-routes/${encodeURIComponent(driver.route_id)}/live-plan`, plan, {
              params: activeWarehouseId && activeWarehouseId !== "all" ? { warehouse_id: activeWarehouseId } : {},
            });
            const optimizedSignature = data.stops
              .filter((stop) => ["Processing", "In Transit"].includes(stop.status))
              .sort((left, right) => left.sequence - right.sequence)
              .map((stop) => stop.order_id)
              .join("|");
            replanState.current.set(driver.route_id, {
              location: currentLocation,
              pendingSignature: optimizedSignature,
              requestedAt: Date.now(),
            });
            setDrivers((current) => current.map((item) => {
              if (item.route_id !== driver.route_id) return item;
              const deliveries = data.stops.map((stop) => ({
                ...(item.deliveries || []).find((delivery) => delivery.order_id === stop.order_id),
                ...stop,
              }));
              const pending = deliveries.filter((delivery) => ["Processing", "In Transit"].includes(delivery.status));
              return {
                ...item,
                origin: data.origin,
                geometry: data.geometry,
                deliveries,
                total_deliveries: deliveries.length,
                completed_deliveries: deliveries.filter((delivery) => delivery.status === "Delivered").length,
                remaining_deliveries: pending.length,
                next_stop: pending.sort((left, right) => left.sequence - right.sequence)[0] || null,
              };
            }));
          } catch (replanError) {
            console.error("Could not recalculate the active delivery route:", replanError);
          }
        }
      } catch (mapsError) {
        console.error("Could not load Google Maps for live route optimization:", mapsError);
      }
    };
    void replanRoutes();
    const timer = window.setInterval(replanRoutes, 15000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [activeWarehouseId]);

  useEffect(() => {
    if (!isGoogleMapsConfigured) return undefined;
    let active = true;
    const updateEtas = async () => {
      const candidates = driversRef.current.filter((driver) => driver.route_id && driver.driver_location && driver.next_stop
        && Number.isFinite(Number(driver.driver_location.lat)) && Number.isFinite(Number(driver.driver_location.lon))
        && Number.isFinite(Number(driver.next_stop.lat)) && Number.isFinite(Number(driver.next_stop.lon))
        && Date.now() - (etaRequestedAt.current.get(driver.route_id) || 0) >= 60000);
      if (!candidates.length) return;
      try {
        const google = await loadGoogleMapsApi();
        if (!active || !mounted.current) return;
        const service = new google.maps.DirectionsService();
        candidates.forEach((driver) => {
          etaRequestedAt.current.set(driver.route_id, Date.now());
          service.route({
            origin: { lat: Number(driver.driver_location.lat), lng: Number(driver.driver_location.lon) },
            destination: { lat: Number(driver.next_stop.lat), lng: Number(driver.next_stop.lon) },
            travelMode: google.maps.TravelMode.DRIVING,
            drivingOptions: {
              departureTime: new Date(),
              trafficModel: google.maps.TrafficModel.BEST_GUESS,
            },
          }, (result, status) => {
            if (!active || !mounted.current || status !== "OK") return;
            const leg = result.routes?.[0]?.legs?.[0];
            const seconds = leg?.duration_in_traffic?.value ?? leg?.duration?.value;
            if (!Number.isFinite(seconds)) return;
            setEtaByRoute((current) => ({ ...current, [driver.route_id]: Date.now() + seconds * 1000 }));
          });
        });
      } catch (etaError) {
        console.error("Could not estimate live driver arrival times:", etaError);
      }
    };
    void updateEtas();
    const timer = window.setInterval(updateEtas, 15000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [activeWarehouseId]);

  const locatedDrivers = drivers.filter((driver) => driver.driver_location
    && Number.isFinite(Number(driver.driver_location.lat))
    && Number.isFinite(Number(driver.driver_location.lon)));
  const locale = lang === "ka" ? "ka-GE" : lang === "ru" ? "ru-RU" : "en";

  return (
    <section className="overflow-hidden rounded-lg border border-border bg-card" data-testid="live-driver-map">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-4 py-3 sm:px-5">
        <div className="flex items-center gap-2.5">
          <LocateFixed className="h-4 w-4 text-highlight" />
          <div>
            <h2 className="text-sm font-semibold">{t("tracking.driversTitle")}</h2>
            <p className="text-xs text-muted-foreground">{t("tracking.driversDescription")}</p>
          </div>
        </div>
        <span className={`flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-[10px] font-semibold ${connected ? "border-delivered/30 bg-delivered/10 text-delivered" : "border-border text-muted-foreground"}`}>
          <Radio className={`h-3 w-3 ${connected ? "animate-pulse" : ""}`} />{connected ? t("tracking.live") : t("tracking.connecting")}
        </span>
      </header>
      <div className="relative h-[300px] w-full sm:h-[390px]">
        <MapContainer center={FALLBACK_CENTER} zoom={11} scrollWheelZoom className="h-full w-full">
          <TileLayer
            attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> &copy; <a href="https://carto.com/attributions">CARTO</a>'
            url="https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png"
          />
          {locatedDrivers.map((driver) => (
            <Marker key={driver.route_id || driver.driver_id} position={[driver.driver_location.lat, driver.driver_location.lon]} icon={driverIcon()}>
              <Popup>
                <strong>{driver.driver_name}</strong><br />
                {driver.driver_phone}<br />
                {driver.orders?.map((order) => order.order_no).join(", ")}<br />
                {driver.driver_location.recorded_at && new Date(driver.driver_location.recorded_at).toLocaleTimeString(locale)}
              </Popup>
            </Marker>
          ))}
          {locatedDrivers.map((driver) => driver.geometry?.length > 1 && (
            <Polyline key={`route-${driver.route_id}`} positions={driver.geometry.map(([lon, lat]) => [lat, lon])}
              pathOptions={{ color: "#e5b94c", weight: 3, opacity: 0.5 }} />
          ))}
          {locatedDrivers.map((driver) => driver.movement_path?.length > 1 && (
            <Polyline key={`movement-${driver.route_id}`} positions={driver.movement_path}
              pathOptions={{ color: "#54a9b5", weight: 4, opacity: 0.9 }} />
          ))}
          <FitDrivers drivers={locatedDrivers} />
        </MapContainer>
        {(loading || (!locatedDrivers.length && !error)) && (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-background/45">
            <div className="flex items-center gap-2 rounded-md border border-border bg-card/95 px-3 py-2 text-xs text-muted-foreground">
              {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <LocateFixed className="h-4 w-4" />}
              {loading ? t("tracking.loading") : t("tracking.waitingForDrivers")}
            </div>
          </div>
        )}
      </div>
      {error && <p role="alert" className="border-t border-border px-4 py-2 text-xs text-destructive">{error}</p>}
      {drivers.length > 0 && (
        <ul className="divide-y divide-border" aria-label={t("tracking.activeDrivers")}>
          {drivers.map((driver) => {
            const total = driver.total_deliveries || 0;
            const completed = driver.completed_deliveries || 0;
            const progress = total ? Math.round((completed / total) * 100) : 0;
            return (
            <li key={driver.driver_id || driver.route_id} className="space-y-2 px-4 py-3 text-xs sm:px-5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="font-medium">{driver.driver_name} <span className={`ml-2 font-normal ${driver.tracking_active ? "text-delivered" : "text-muted-foreground"}`}>{driver.tracking_active ? t("tracking.live") : t("tracking.notTracking")}</span></span>
                <time className="font-mono text-muted-foreground">{driver.driver_location?.recorded_at ? new Date(driver.driver_location.recorded_at).toLocaleTimeString(locale) : "—"}</time>
              </div>
              {total > 0 && (
                <>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-muted-foreground">
                    <span>{t("tracking.completedDeliveries")}: {completed}/{total}</span>
                    <span>{t("tracking.remainingDeliveries")}: {driver.remaining_deliveries || 0}</span>
                    {etaByRoute[driver.route_id] && <span className="inline-flex items-center gap-1"><Clock3 className="h-3 w-3" />{t("tracking.eta")}: {new Date(etaByRoute[driver.route_id]).toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" })}</span>}
                    {driver.tracking_active && driver.driver_location && <span>{driver.stopped_duration_seconds >= 120
                      ? `${t("tracking.stopped")} · ${Math.floor(driver.stopped_duration_seconds / 60)} ${t("route.minutes")}`
                      : t("tracking.moving")}</span>}
                  </div>
                  <div className="h-1.5 overflow-hidden rounded-full bg-secondary" role="progressbar" aria-valuenow={progress} aria-valuemin={0} aria-valuemax={100}>
                    <div className="h-full rounded-full bg-delivered transition-[width]" style={{ width: `${progress}%` }} />
                  </div>
                  {driver.deliveries?.length > 0 && (
                    <ul className="grid gap-1 text-[11px] text-muted-foreground sm:grid-cols-2">
                      {driver.deliveries.map((delivery) => (
                        <li key={delivery.order_id} className="flex min-w-0 items-center justify-between gap-2">
                          <span className="truncate">{delivery.order_no} · {delivery.retailer_name}</span>
                          <span className="shrink-0">{t(`status.${delivery.status}`)}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </>
              )}
            </li>
          );})}
        </ul>
      )}
    </section>
  );
}