// mahn-letter.jsx — Vorschau der tatsächlich erzeugten Serienbrief-PDF.

function pdfBlobUrlMH(pdfBase64) {
  const binary = window.atob(pdfBase64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
}

function previewErrorMessageMH(error) {
  return "Die PDF-Vorschau konnte nicht geladen werden."
    + (error?.message ? " " + error.message : "");
}

function LetterPreviewMH({ d }) {
  const payload = {
    belege: d.posten.map((posten) => posten.beleg),
    dunningType: d.dunningType,
    mahndatum: d.mahndatum,
    fristTage: d.fristTage,
    mahngebuehr: d.gebuehr,
    zinssatz: d.zinssatz,
    zinsenAktiv: d.zinsenAktiv,
    serienbriefVorlage: d.letterOverride,
    expectedStageTemplate: d.expectedStageTemplate,
    kontonummer: d.kontonummer,
    variablen: d.variablen,
    invoiceRemarks: d.invoiceRemarks,
    dunning: d.dunning,
  };
  const signature = JSON.stringify([d.mieter.id, d.letterChosen, d.serienbriefVorlage, payload]);
  return <LetterPreviewRequestMH key={signature} d={d} payload={payload} />;
}

function LetterPreviewRequestMH({ d, payload }) {
  const actions = window.MAHN_ACTIONS;
  const unavailable = !actions?.previewDunning ? "PDF-Vorschau ist in dieser Umgebung nicht verfügbar."
    : d.dunning ? ""
    : !payload.belege.length ? "Bitte mindestens einen Posten auswählen."
    : !d.letterChosen ? "Bitte eine Serienbriefvorlage für die Vorschau auswählen."
    : !d.serienbriefVorlage ? "Für diese Mahnstufe ist keine Serienbrief-Vorlage hinterlegt."
    : "";
  const [preview, setPreview] = React.useState({ url: "", loading: !unavailable, error: unavailable });
  const urlRef = React.useRef("");
  const frameRef = React.useRef(null);

  React.useEffect(() => {
    if (unavailable) return undefined;
    let active = true;
    const timeout = window.setTimeout(async () => {
      try {
        const result = await actions.previewDunning(payload);
        if (!active) return;
        if (!result?.pdf_base64) throw new Error("Der Server hat keine PDF-Vorschau geliefert.");
        urlRef.current = pdfBlobUrlMH(result.pdf_base64);
        setPreview({ url: urlRef.current, loading: false, error: "" });
      } catch (error) {
        if (!active) return;
        setPreview({ url: "", loading: false, error: previewErrorMessageMH(error) });
      }
    }, 900);

    return () => {
      active = false;
      window.clearTimeout(timeout);
      if (urlRef.current) URL.revokeObjectURL(urlRef.current);
      urlRef.current = "";
    };
  }, []);

  React.useEffect(() => {
    window.MAHN_PREVIEW_PRINT = () => {
      try {
        frameRef.current?.contentWindow?.focus();
        frameRef.current?.contentWindow?.print();
      } catch (_error) {
        if (urlRef.current) window.open(urlRef.current, "_blank", "noopener");
      }
    };
    return () => {
      delete window.MAHN_PREVIEW_PRINT;
    };
  }, []);

  return (
    <div className="mh-pdf-preview" data-screen-label="Serienbrief-PDF-Vorschau">
      <div className="mh-pdf-preview-head">
        <div>
          <strong>Serienbrief-PDF</strong>
          <span>{d.serienbriefVorlage || d.vorlageLabel}</span>
        </div>
        {preview.loading && <span className="mh-pdf-preview-status">wird aktualisiert …</span>}
      </div>

      {preview.error && (
        <div className="mh-pdf-preview-error" role="status">{preview.error}</div>
      )}
      {preview.loading && !preview.url && (
        <div className="mh-pdf-preview-empty">PDF wird erzeugt …</div>
      )}
      {preview.url && (
        <div className="mh-pdf-preview-frame-wrap">
          <iframe
            ref={frameRef}
            className="mh-pdf-preview-frame"
            src={preview.url}
            title="Vorschau des Mahnungsschreibens"
          />
        </div>
      )}
    </div>
  );
}

Object.assign(window, { LetterPreviewMH });
