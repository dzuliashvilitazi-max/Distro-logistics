export const GEORGIAN_BANKS = [
  "საქართველოს ბანკი",
  "თიბისი ბანკი",
  "ლიბერთი ბანკი",
  "პროკრედიტ ბანკი",
  "ტერაბანკი",
  "ბაზისბანკი",
  "კრედო ბანკი",
  "ხალიკ ბანკი",
  "ვითიბი ბანკი",
];

export const normalizeIban = (v) => (v || "").replace(/\s+/g, "").toUpperCase();

export const validateGeorgianIban = (value) => {
  const iban = normalizeIban(value);
  if (!iban) return { status: "empty" };
  if (!/^[A-Z0-9]+$/.test(iban) || !iban.startsWith("GE")) return { status: "format" };
  if (iban.length !== 22 || !/^GE\d{2}[A-Z]{2}\d{16}$/.test(iban)) return { status: "format" };

  const rearranged = iban.slice(4) + iban.slice(0, 4);
  let remainder = 0;
  for (const character of rearranged) {
    const expanded = /[A-Z]/.test(character) ? String(character.charCodeAt(0) - 55) : character;
    for (const digit of expanded) remainder = (remainder * 10 + Number(digit)) % 97;
  }
  return { status: remainder === 1 ? "valid" : "checksum" };
};

export const isValidGeIban = (value) => validateGeorgianIban(value).status === "valid";
