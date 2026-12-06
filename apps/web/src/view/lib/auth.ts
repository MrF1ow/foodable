// The household's own minimum for every new password (first-user sign-up
// and members added in Settings). Stricter than GoTrue's default of 6;
// existing accounts with shorter passwords still sign in.
export const MIN_PASSWORD_LENGTH = 12;
// Fixed bcrypt hash so unknown-email sign-in still runs Bun.password.verify.
export const DUMMY_PASSWORD_HASH =
    "$2b$10$5pc/WMgCYJtPxZ3BH1Ccz.jWAQFEavBIGuDkytwIuSpPn9WqjSJSK";
