// Restream's split downloads are available only inside Storage. Keep the browser
// session private. The parent consumes a private pipe, never log a download link.
const fs = require("node:fs")
const path = require("node:path")
const [profile, event, title] = process.argv.slice(2)

function playwright() {
  try {
    return require("playwright")
  } catch {
    const cache = path.join(process.env.HOME, ".npm/_npx")
    const packages = fs.readdirSync(cache)
      .map(dir => path.join(cache, dir, "node_modules/playwright"))
      .filter(dir => fs.existsSync(path.join(dir, "package.json")))
    return require(packages.sort((a,b) => fs.statSync(b).mtimeMs - fs.statSync(a).mtimeMs)[0])
  }
}

async function collect(page) {
  // Match a unique title, then require the modal request to confirm the UUID.
  const heading = page.getByText(title, {exact: true})
  await heading.waitFor()
  const row = heading.locator('xpath=ancestor::*[.//button[@title="Download" or @aria-label="Download" or normalize-space(.)="Download"]][1]')
  const download = row.getByRole("button", {name: "Download", exact: true})
  await Promise.all([
    page.waitForResponse(r => r.ok() && new URL(r.url()).pathname.includes('/events/' + event + '/recordings')),
    download.click()
  ])
  const group = page.getByText("Split video tracks", {exact: true})
  await group.waitFor()
  const cameras = page.getByText(/ • Camera$/)
  if (!await cameras.count()) await group.click()
  await cameras.first().waitFor()
  // The web app creates an anchor on demand. Intercept even detached
  // anchors before Chromium starts a second multi-gigabyte transfer.
  await page.evaluate(() => {
    const click = HTMLAnchorElement.prototype.click
    HTMLAnchorElement.prototype.click = function () {
      if (this.protocol === "https:" && this.pathname.endsWith(".mkv")) {
        window.pendingCamera = this.href
      } else {
        click.call(this)
      }
    }
  })
  const tracks = []
  for (const camera of await cameras.all()) {
    const participant = (await camera.innerText()).replace(/ • Camera$/, "").trim()
    await page.evaluate(() => { window.pendingCamera = null })
    await camera.locator("xpath=ancestor::button[1]").click()
    await page.waitForFunction(() => !!window.pendingCamera)
    const url = await page.evaluate(() => window.pendingCamera)
    if (!participant || tracks.some(t => t.url === url)) throw Error()
    tracks.push({participant, url})
  }
  if (tracks.length) fs.writeFileSync(Number(process.env.VODCHAPTERS_PIPE), JSON.stringify(tracks))
}

async function main() {
  fs.mkdirSync(profile, {recursive: true, mode: 0o700})
  const context = await playwright().chromium.launchPersistentContext(profile, {
    headless: Boolean(event), acceptDownloads: false
  })
  try {
    const page = context.pages()[0] || await context.newPage()
    page.setDefaultTimeout(15000)
    await page.goto("https://app.restream.io/video-storage/recordings", {waitUntil: "domcontentloaded"})
    if (event) await collect(page)
    else await new Promise(resolve => context.on("close", resolve))
  } finally {
    await context.close()
  }
}

if (require.main === module) main().catch(() => { process.exitCode = 1 })
module.exports = { collect, playwright }
