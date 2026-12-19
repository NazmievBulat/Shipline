import i18n from "i18next";
import home from "./locales/en/home.json";
import results from "./locales/en/results.json";

i18n.init({resources: {en: {home, results}}});
export default i18n;
