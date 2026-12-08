// One address, the shape the server accepts (frappe.utils.validate_email_address).
const LOCAL = "[a-z0-9!#$%&'*+/=?^_`{|}~-]+"
const LABEL = "[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
const EMAIL = new RegExp(`^${LOCAL}(?:\\.${LOCAL})*@(?:${LABEL}\\.)+${LABEL}$`, "i")

/** Whether a typed email can be saved: blank (it is optional) or one complete address. */
export const isEmailComplete = (email: string) => !email.trim() || EMAIL.test(email.trim())
