import { useState } from "react";
import { CheckCircle2 } from "lucide-react";
import { useI18n } from "@/context/I18nContext";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { normalizeIban, validateGeorgianIban } from "@/lib/banks";

export function GeorgianIbanField({ id, value, onChange, required = false, testId }) {
  const { t } = useI18n();
  const [touched, setTouched] = useState(false);
  const validation = validateGeorgianIban(value);
  const showError = validation.status !== "valid" && (touched || (value || "").length > 0);
  const message = validation.status === "valid"
    ? t("iban.valid")
    : validation.status === "empty"
      ? (touched && required ? t("iban.required") : "")
      : t(validation.status === "format" ? "iban.format" : "iban.invalid");

  return (
    <div>
      <Label htmlFor={id}>{t("reg.iban")} {required && "*"}</Label>
      <Input
        id={id}
        required={required}
        value={value || ""}
        onChange={(event) => onChange(normalizeIban(event.target.value))}
        onBlur={() => setTouched(true)}
        placeholder="GE00XX0000000000000000"
        maxLength={22}
        autoComplete="off"
        aria-invalid={showError}
        aria-describedby={message ? `${id}-validation` : undefined}
        className={`mt-1.5 ${validation.status === "valid" ? "border-delivered" : showError ? "border-destructive" : ""}`}
        data-testid={testId}
      />
      {message && (
        <p
          id={`${id}-validation`}
          role="status"
          aria-live="polite"
          className={`mt-1 flex items-start gap-1 text-xs ${validation.status === "valid" ? "text-delivered" : "text-destructive"}`}
        >
          {validation.status === "valid" && <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0" />}
          <span>{message}</span>
        </p>
      )}
      {validation.status === "valid" && <p className="mt-1 text-xs text-muted-foreground">{t("iban.notVerified")}</p>}
      {showError && validation.status !== "empty" && (
        <p className="mt-1 text-xs text-muted-foreground">{t("iban.retry")}</p>
      )}
    </div>
  );
}
