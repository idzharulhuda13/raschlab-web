// Layout of the analysis summary, two pages at most. Every number and variable sentence arrives ready-made
// from app/summary_pdf.py; only the fixed sentences live here.
#let d = json(bytes(sys.inputs.summary))
#let k = if sys.inputs.fit == "normal" { 1 } else { 0.87 }
#let green-ink = rgb("#0E5A47")
#let red-ink = rgb("#A32222")
#let muted = rgb("#59635F")
#let rule-c = rgb("#CFC8BC")

#set document(title: d.title, date: none)
#set page(paper: "a4", margin: (x: 19mm, top: 16mm, bottom: 15mm),
  footer: context text(7.5pt * k, fill: muted)[#d.title #h(1fr) Halaman #counter(page).display() dari #counter(page).final().first()])
#set text(font: "IBM Plex Sans", size: 9.8pt * k, fill: rgb("#1E2422"), lang: "id", hyphenate: false)
#set par(leading: 0.62em, spacing: 0.85em)
#show heading: it => block(above: 1.35em, below: 0.65em, text(12.5pt * k, weight: "semibold", fill: green-ink, it.body))

#text(9pt * k, fill: muted)[Ringkasan analisis butir]
#v(-0.5em)
// File names often have no spaces, so long runs get invisible break points.
#text(if d.title.len() > 40 { 15pt } else { 19pt }, weight: "bold", d.title.replace(regex("\S{20}"), m => m.text + "\u{200b}"))
#v(-0.7em)
#text(9.3pt * k, fill: muted)[#d.size]
#v(0.2em)
#text(12pt * k, weight: "medium")[#par(leading: 0.6em, d.lead)]

= Butir yang perlu ditinjau
#d.rule

#if d.table.len() > 0 {
  set text(8.6pt * k)
  set par(leading: 0.5em)
  table(
    columns: (auto, auto, auto, auto, 19mm, 1fr, 1fr),
    align: (left, right, right, right, right, left, left),
    stroke: (x, y) => (bottom: if y == 0 { 0.8pt + green-ink } else { 0.4pt + rule-c }),
    inset: (x: 5pt, y: 5pt),
    table.header(..([Butir], [Benar], [Infit], [Korelasi], [Korelasi menurut model], [Yang terlihat], [Yang perlu dicek]).map(x => text(weight: "semibold", x))),
    ..d.table.map(b => (text(weight: "bold", fill: red-ink, b.name), b.right, b.infit, b.corr, b.expected, b.seen, b.check)).flatten()
  )
  text(8.2pt * k, fill: muted)[Korelasi menunjukkan apakah peserta kuat lebih sering benar. Kalau nilainya jauh di bawah korelasi menurut model, butir itu tidak memisahkan peserta kuat dari yang lemah.]
}
#for c in d.notes [
  #par[*#c.at(0):* #c.at(1)]
]

= Pengecoh
#if d.distractors == none [
  Jawaban di data ini dibaca sebagai benar atau salah saja, jadi pengecoh tidak bisa diperiksa. Untuk memeriksanya, dibutuhkan huruf jawaban tiap peserta dan kunci jawabannya.
] else [
  #if d.distractors.panels.len() > 0 [
    Batang menunjukkan berapa banyak peserta yang memilih tiap opsi. Angka korelasi menunjukkan siapa pemilihnya: positif berarti cenderung peserta kuat, negatif berarti cenderung peserta lemah. Di butir yang sehat, korelasi kunci paling tinggi dan pengecohnya negatif.
    #v(0.2em)
    #grid(columns: (1fr,) * calc.max(2, d.distractors.panels.len()), column-gutter: 9mm,
      ..d.distractors.panels.map(p => block(breakable: false)[
        #set text(8.6pt * k)
        #grid(columns: (1fr, auto), text(10pt * k, weight: "bold", fill: red-ink, p.name), align(bottom, text(7.8pt * k, fill: muted)[korelasi]))
        #v(-0.4em)
        #line(length: 100%, stroke: 0.4pt + rule-c)
        #v(-0.4em)
        #grid(columns: (auto, 1fr, auto, auto), column-gutter: 5pt, row-gutter: 5.5pt, align: (left + horizon, left + horizon, right + horizon, right + horizon),
          ..p.options.map(o => (
            if o.key { text(weight: "bold", fill: green-ink)[#o.code kunci] } else { o.code },
            rect(width: calc.max(o.share, 0.004) * 100%, height: 8pt * k, fill: if o.key { green-ink } else { rgb("#B9AFA1") }),
            o.pct, h(4pt) + o.corr)).flatten())
      ]))
    #v(0.2em)
  ]
  #par[*Pengecoh yang hampir tidak dipilih:* #d.distractors.rare]
]

#if sys.inputs.fit != "flow" and d.distractors != none and d.distractors.panels.len() > 0 { pagebreak() }
= Peta Wright: apakah kesulitannya pas
#let row-h = calc.min(3.5mm, 122mm / d.map.len())
#grid(columns: (1.45fr, 1fr), column-gutter: 8mm,
  {
    set text(calc.min(7.6pt, row-h * 0.76))
    grid(columns: (9mm, 0.75fr, 1.4fr), column-gutter: 0pt, row-gutter: 0pt,
      text(weight: "semibold")[Logit], align(right)[#text(weight: "semibold")[Jumlah peserta]#h(4pt)], [#h(4pt)#text(weight: "semibold")[Butir]],
      grid.cell(colspan: 3, v(1.2mm)),
      ..d.map.map(r => (
        grid.cell(align: right + horizon, block(height: row-h, inset: (right: 3pt), align(horizon, text(fill: muted, r.at)))),
        block(height: row-h, width: 100%, stroke: (right: 0.7pt + green-ink), layout(room => align(right + horizon,
          if r.n > 0 { grid(columns: 2, column-gutter: 3pt, align: horizon, [#r.n],
            rect(width: calc.max(r.share * (room.width - 8mm), 0.5mm), height: row-h * 0.74, fill: rgb("#8FB5A7"))) }))),
        block(height: row-h, inset: (left: 4pt), align(horizon, {
          r.items.map(b => if b.review { underline(text(weight: "bold", fill: red-ink, b.name)) } else { b.name }).join([ ])
          if r.more > 0 [ +#r.more lagi]
        })),
      )).flatten())
  },
  [
    #set par(spacing: 0.95em)
    Kemampuan peserta (kiri) dan kesulitan butir (kanan) diletakkan pada satu skala, dengan satuan logit. Makin ke atas, pesertanya makin mampu dan butirnya makin sulit.#if d.table.len() > 0 [ Butir bergaris bawah perlu ditinjau.] Tiap baris dibulatkan ke #d.map_step logit.

    #for p in d.reading { par(p) }

    *Membaca logit.* Yang dilihat adalah kemampuan dikurangi kesulitan:
    #v(-0.3em)
    #set text(8.8pt * k)
    #table(columns: (auto,) + (1fr,) * 5, stroke: (x, y) => (bottom: 0.4pt + rule-c), inset: (x: 2.5pt, y: 3.5pt), align: (left,) + (right,) * 5,
      [Selisih], [−2], [−1], [0], [+1], [+2],
      [Peluang benar], [12%], [27%], [50%], [73%], [88%])
  ])

= Reliabilitas
#for p in d.reliability { par(p) }

= Batas analisis ini
#set list(indent: 0pt, body-indent: 5pt, spacing: 0.6em)
- Angka menunjukkan butir mana yang polanya janggal, bukan penyebabnya. Keputusan memperbaiki atau membuang tetap di tangan penulis soal.
- Tidak diperiksa: apakah butir merugikan kelompok tertentu (DIF), apakah tes mengukur satu kemampuan saja, dan apakah jawaban satu butir memengaruhi butir lain. Kalau tesis atau jurnalnya mensyaratkan ini, perlu analisis tambahan.
- Hanya untuk jawaban benar atau salah, termasuk pilihan ganda. Angket berskala dan nilai uraian tidak bisa.
- Hasil berlaku untuk kelompok peserta ini. Kelompok lain bisa memberi reliabilitas yang berbeda.
#for b in d.limits [
  - #b
]

#v(0.3em)
#line(length: 100%, stroke: 0.4pt + rule-c)
#v(-0.3em)
#set text(8pt * k, fill: muted)
*Cara hitung.* #d.method #d.threshold (#link("https://www.rasch.org/rmt/rmt83b.htm")[rasch.org/rmt/rmt83b.htm]). Jumlah tingkat kemampuan dihitung dari separation (#link("https://www.rasch.org/rmt/rmt63i.htm")[rasch.org/rmt/rmt63i.htm]). Semua angka per butir, opsi, dan peserta ada di berkas Excel hasil analisis ini.
