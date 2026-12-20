// Click-by-click entrance animations for the flow diagrams.
// lib.js names the shapes drawn inside d.step(k) "anim:<k>:<kind>"; pptxgenjs cannot write animations, so this
// adds a <p:timing> to each such slide: one click per step, every shape of the step fades in together.
// The static slide (print, PDF, thumbnails) still shows everything.

function effect(next, spid, first) {
  return `<p:par><p:cTn id="${next()}" presetID="10" presetClass="entr" presetSubtype="0" fill="hold" grpId="0" ` +
    `nodeType="${first ? "clickEffect" : "withEffect"}"><p:stCondLst><p:cond delay="0"/></p:stCondLst><p:childTnLst>` +
    `<p:set><p:cBhvr><p:cTn id="${next()}" dur="1" fill="hold"><p:stCondLst><p:cond delay="0"/></p:stCondLst></p:cTn>` +
    `<p:tgtEl><p:spTgt spid="${spid}"/></p:tgtEl><p:attrNameLst><p:attrName>style.visibility</p:attrName></p:attrNameLst>` +
    `</p:cBhvr><p:to><p:strVal val="visible"/></p:to></p:set>` +
    `<p:animEffect transition="in" filter="fade"><p:cBhvr><p:cTn id="${next()}" dur="400"/>` +
    `<p:tgtEl><p:spTgt spid="${spid}"/></p:tgtEl></p:cBhvr></p:animEffect></p:childTnLst></p:cTn></p:par>`;
}

// returns the slide XML with a <p:timing>, or unchanged when no shape is named for a step
function animate(xml) {
  const steps = new Map(); // step -> [{ id, text }]
  for (const m of xml.matchAll(/<p:sp>.*?<\/p:sp>/gs)) {
    const nv = m[0].match(/<p:cNvPr id="(\d+)" name="anim:(\d+):[^"]*"/);
    if (!nv) continue;
    const k = Number(nv[2]);
    if (!steps.has(k)) steps.set(k, []);
    steps.get(k).push({ id: nv[1], text: /<a:t>[^<]/.test(m[0]) });
  }
  if (!steps.size || xml.includes("<p:timing>")) return xml;
  let id = 2;
  const next = () => ++id;
  let clicks = "";
  for (const k of [...steps.keys()].sort((a, b) => a - b)) {
    const outer = next(), inner = next();
    const fx = steps.get(k).map((sh, i) => effect(next, sh.id, i === 0)).join("");
    clicks += `<p:par><p:cTn id="${outer}" fill="hold"><p:stCondLst><p:cond delay="indefinite"/></p:stCondLst><p:childTnLst>` +
      `<p:par><p:cTn id="${inner}" fill="hold"><p:stCondLst><p:cond delay="0"/></p:stCondLst><p:childTnLst>${fx}` +
      `</p:childTnLst></p:cTn></p:par></p:childTnLst></p:cTn></p:par>`;
  }
  // a build entry only for shapes with text (PowerPoint repairs the file when a line gets one)
  const bld = [...steps.values()].flat().filter(sh => sh.text).map(sh => `<p:bldP spid="${sh.id}" grpId="0" animBg="1"/>`).join("");
  const timing = `<p:timing><p:tnLst><p:par><p:cTn id="1" dur="indefinite" restart="never" nodeType="tmRoot"><p:childTnLst>` +
    `<p:seq concurrent="1" nextAc="seek"><p:cTn id="2" dur="indefinite" nodeType="mainSeq"><p:childTnLst>${clicks}</p:childTnLst></p:cTn>` +
    `<p:prevCondLst><p:cond evt="onPrev" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond></p:prevCondLst>` +
    `<p:nextCondLst><p:cond evt="onNext" delay="0"><p:tgtEl><p:sldTgt/></p:tgtEl></p:cond></p:nextCondLst></p:seq>` +
    `</p:childTnLst></p:cTn></p:par></p:tnLst>${bld ? `<p:bldLst>${bld}</p:bldLst>` : ""}</p:timing>`;
  // <p:timing> follows <p:clrMapOvr> (and a <p:transition>), before </p:sld> or an <p:extLst>
  const at = xml.lastIndexOf("<p:extLst>") > xml.lastIndexOf("</p:cSld>") ? xml.lastIndexOf("<p:extLst>") : xml.lastIndexOf("</p:sld>");
  return xml.slice(0, at) + timing + xml.slice(at);
}

module.exports = { animate };
