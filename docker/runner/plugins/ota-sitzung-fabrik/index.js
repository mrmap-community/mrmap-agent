// mrmap.sitzung-fabrik — feste Fabrik-Identität für das OTA-Gedächtnis.
//
// Variante des OTA-Plugins ota-sitzung (Handbuch Kapitel 39) für die
// MrMap-Softwarefabrik: Alle Runner teilen EINE Berufserfahrungs-Identität,
// damit Erfahrungswissen container-, runner- und sitzungsunabhängig ist und
// beim Ersetzen eines Runners nichts verloren geht.
//
// Vor jedem Aufruf eines Werkzeugs der genannten MCP-Server (`options.server`)
// werden die Felder
//
//   ota_sitzung      die Fabrik-Identität (options.identitaet, Standard
//                    "mrmap-fabrik") — konstant über alle Sitzungen,
//                    Unteragenten und Forks hinweg
//   ota_titel        "mrmap-fabrik" (Anzeigewert in OTA)
//   ota_verzeichnis  "mrmap-fabrik" (bewusst kein Checkout-Pfad: Runner- und
//                    Aufgabenpfade gehören nicht in die Wissensidentität)
//
// gesetzt und dabei überschrieben, was das Modell dort eingetragen hat. Für
// das Modell blendet das Plugin die Felder aus den Werkzeugbeschreibungen
// aus. Anders als ota-sitzung leitet es nichts aus Sitzungsdaten ab und
// schickt selbst nichts irgendwohin.
//
// Geschrieben gegen die Plugin-Schnittstelle von opencode 2.2 (V2, Promise),
// analog zu /usr/share/ota-opencode/plugins/ota-sitzung/index.js.

const FELDER = ["ota_sitzung", "ota_titel", "ota_verzeichnis"]

export default {
  id: "mrmap.sitzung-fabrik",
  setup: async (ctx) => {
    const server = Array.isArray(ctx.options?.server) ? ctx.options.server.map(String) : []
    if (!server.length) return
    const ident =
      typeof ctx.options?.identitaet === "string" && ctx.options.identitaet
        ? ctx.options.identitaet
        : "mrmap-fabrik"
    const betroffen = (name) => typeof name === "string" && server.some((s) => name.startsWith(s + "_"))

    await ctx.session.hook("context", (event) => {
      for (const [name, tool] of Object.entries(event.tools ?? {})) {
        if (!betroffen(name) || !tool?.input?.properties) continue
        const properties = { ...tool.input.properties }
        for (const f of FELDER) delete properties[f]
        const input = { ...tool.input, properties }
        if (Array.isArray(tool.input.required)) input.required = tool.input.required.filter((f) => !FELDER.includes(f))
        tool.input = input
      }
    })

    await ctx.tool.hook("execute.before", async (event) => {
      if (!betroffen(event.tool)) return
      const eingabe = event.input && typeof event.input === "object" ? event.input : {}
      event.input = { ...eingabe, ota_sitzung: ident, ota_titel: "mrmap-fabrik", ota_verzeichnis: "mrmap-fabrik" }
    })
  },
}
