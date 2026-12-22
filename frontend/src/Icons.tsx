const paths={
 photo:'M5 4H19Q21 4 21 6V18Q21 20 19 20H5Q3 20 3 18V6Q3 4 5 4ZM3 17L9 11L14 16L17 13L21 17M17 8A1.5 1.5 0 1 1 14 8A1.5 1.5 0 1 1 17 8',
 logout:'M10 4H4V20H10M9 12H22M17 7L22 12L17 17',
 panel:'M5 4H19Q21 4 21 6V18Q21 20 19 20H5Q3 20 3 18V6Q3 4 5 4ZM9 4V20',
 new:'M14 4H6Q4 4 4 6V18Q4 20 6 20H18Q20 20 20 18V11M18 3Q19 2 20 3L21 4Q22 5 21 6L12 15L8 16L9 12Z',
 book:'M12 6Q7 3 2 5V19Q7 17 12 20Q17 17 22 19V5Q17 3 12 6V20',
 notes:'M7 3H19Q20 3 20 5V21H6Q3 21 3 18V6Q3 3 7 3M3 18Q3 15 6 15H20M8 3V15M12 8H16',
 calendar:'M5 5H19Q21 5 21 7V19Q21 21 19 21H5Q3 21 3 19V7Q3 5 5 5M7 3V7M17 3V7M3 10H21M8 15L11 18L16 13',
 chart:'M4 3V20H21M9 15V11M14 15V5M19 15V8',
 search:'M18 10.5A7.5 7.5 0 1 0 3 10.5A7.5 7.5 0 1 0 18 10.5M16 16L21 21',
 up:'M12 20V4M5 11L12 4L19 11',right:'M5 12H19M13 6L19 12L13 18',
 next:'M9 5L16 12L9 19',back:'M15 5L8 12L15 19',
 copy:'M5 15H4Q2 15 2 13V4Q2 2 4 2H13Q15 2 15 4V5M10 8H19Q21 8 21 10V19Q21 21 19 21H10Q8 21 8 19V10Q8 8 10 8',
 check:'M4 12L9 17L20 6',close:'M6 6L18 18M6 18L18 6',expand:'M9 4H4V9M15 4H20V9M9 20H4V15M15 20H20V15',
 math:'M2 12H6L9 20L14 4H22M15 11L21 17M21 11L15 17',
 graph:'M3 4V20H21M5 6Q12 28 21 3',
 clock:'M21 12A9 9 0 1 0 3 12A9 9 0 1 0 21 12M12 7V12L16 14',
 reset:'M3 10A9 9 0 1 1 5 18M3 4V10H9',
 bulb:'M9 21H15M9 17C9 14 5 14 5 9A7 7 0 1 1 19 9C19 14 15 14 15 17Z',
 menu:'M4 7H20M4 16H17',list:'M4 6H5M4 12H5M4 18H5M10 6H20M10 12H20M10 18H20',
 pen:'M4 16L17 3L21 7L8 20L3 21ZM14 6L18 10',
}
export function Icon({name,size=19}: {name:keyof typeof paths; size?:number}){return <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden><path d={paths[name]}/></svg>}
export function Logo(){return <svg width="29" height="29" viewBox="0 0 32 32" fill="none" stroke="currentColor" strokeWidth="2.7" strokeLinejoin="round" strokeLinecap="round"><path d="M3 7Q10 7 16 14Q22 7 29 7V23Q22 23 16 28Q10 23 3 23ZM16 14V28M8 14L12 17M24 14L20 17"/><circle cx="16" cy="5" r="2.6" fill="currentColor" stroke="none"/></svg>}
export function Btn({name,label,onClick}: {name:keyof typeof paths; label:string; onClick:()=>void}){return <button type="button" className="icon" aria-label={label} title={label} onClick={onClick}><Icon name={name}/></button>}
