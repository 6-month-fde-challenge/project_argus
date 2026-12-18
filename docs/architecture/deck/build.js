// ARGUS architecture deck. Usage: node build.js <output.pptx>
const pptxgen = require("pptxgenjs");
const { Deck, C } = require("./lib");
const s2 = require("./slides2");
const s3 = require("./slides3");
const slides = [...require("./slides"), s2.scenarios, s2.network, s2.request, s2.gpuhost, s2.stream, s2.streamPage, s2.training,
  s3.ladder, s3.handover, s3.buckets, s3.identity, s3.logs, s3.cicd, s3.local, s3.rehearsal, s3.uis, s3.setup];

const out = process.argv[2] || "ARGUS_Architecture.pptx";
const pres = new pptxgen();
pres.layout = "LAYOUT_WIDE"; // 13.333 x 7.5 in
pres.title = "ARGUS architecture";
pres.subject = "Project ARGUS: local, Hyperstack and AWS architecture";
pres.company = "VKPayments";
pres.theme = { headFontFace: "Calibri", bodyFontFace: "Calibri" };
const d = new Deck(pres);
slides.forEach((fn, i) => fn(pres, d, i + 1));
// write, then drop the ZIP's folder entries (some cloud services refuse a file that has them)
pres.writeFile({ fileName: out }).then(async (f) => {
  const JSZip = require("jszip");
  const fs = require("fs");
  const src = await JSZip.loadAsync(fs.readFileSync(f));
  const dst = new JSZip(); // files only, in the same order ([Content_Types].xml first)
  for (const [name, entry] of Object.entries(src.files)) {
    if (!entry.dir) dst.file(name, await entry.async("nodebuffer"), { createFolders: false });
  }
  fs.writeFileSync(f, await dst.generateAsync({ type: "nodebuffer", compression: "DEFLATE" }));
  console.log("wrote " + f);
});
