import { Pipe, PipeTransform } from "@angular/core";

/*
 * Convert bytes into largest possible unit.
 * Takes an precision argument that defaults to 2, then optionally the
 * comma-separated unit names and the locale of the decimal separator.
 * Usage:
 *   bytes | fileSize:precision
 * Example:
 *   {{ 1024 |  fileSize}}
 *   formats to: 1 KB
 * Source: https://gist.github.com/JonCatmull/ecdf9441aaa37
 *         336d9ae2c7f9cb7289a#file-file-size-pipe-ts
*/
@Pipe({name: "fileSize", standalone: true})
export class FileSizePipe implements PipeTransform {

  transform(bytes = 0, precision = 2, units = "B,KB,MB,GB,TB,PB", locale = "en"): string {
    if (isNaN(parseFloat(String(bytes))) || !isFinite(bytes)) { return "?"; }

    let unit = 0;

    while (bytes >= 1024) {
      bytes /= 1024;
      unit++;
    }

    const value = Number(bytes.toPrecision(+precision))
      .toLocaleString(locale, { useGrouping: false, maximumFractionDigits: 20 });
    return value + " " + units.split(",")[unit];
  }
}
