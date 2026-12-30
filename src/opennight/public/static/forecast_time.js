/* Time at the selected place, shared by the aurora and meteor forecasts. */
function forecastTime(iso, zone, opts, locale) {
  if (zone) opts.timeZone = zone;
  try { return new Date(iso).toLocaleString(locale || [], opts); }
  catch (e) { delete opts.timeZone; return new Date(iso).toLocaleString(locale || [], opts); }
}

// The server's hours are whole in UTC: half past in India, quarter to in Nepal.
function hourText(iso, zone) {
  var past = +forecastTime(iso, zone, { minute: "numeric" }, "en");
  return forecastTime(iso, zone, past ? { hour: "numeric", minute: "2-digit" } : { hour: "numeric" });
}
